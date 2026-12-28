"""Sports game (moneyline) identification for cross-venue matching.

Works for any league or sport both venues list (soccer, tennis, basketball,
hockey, cricket, esports...). A game market is reduced to: the two
participants, the game date, and what pays YES (one participant, or a tie).
Two markets are the same contract only when participants, date and the YES
outcome all agree. Anything that cannot be resolved returns None (no match).

Kalshi: event tickers like KXEPLGAME-26DEC26AVLLEE; each outcome is its own
market (yes_sub_title = team, or "Tie"). Polymarket: game events carry
sportsMarketType "moneyline"; two named outcomes (A vs B), or for three-way
sports one Yes/No market per team plus a draw market.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..core.models import NormalizedMarket, Venue

EASTERN = ZoneInfo("America/New_York")

# "City|Nickname|ABBR[,ALT]" per team.
_TEAMS = {
    "NBA": """Atlanta|Hawks|ATL
Boston|Celtics|BOS
Brooklyn|Nets|BKN,BRK
Charlotte|Hornets|CHA
Chicago|Bulls|CHI
Cleveland|Cavaliers|CLE
Dallas|Mavericks|DAL
Denver|Nuggets|DEN
Detroit|Pistons|DET
Golden State|Warriors|GSW,GS
Houston|Rockets|HOU
Indiana|Pacers|IND
Los Angeles|Clippers|LAC
Los Angeles|Lakers|LAL
Memphis|Grizzlies|MEM
Miami|Heat|MIA
Milwaukee|Bucks|MIL
Minnesota|Timberwolves|MIN
New Orleans|Pelicans|NOP,NO
New York|Knicks|NYK,NY
Oklahoma City|Thunder|OKC
Orlando|Magic|ORL
Philadelphia|76ers|PHI
Phoenix|Suns|PHX,PHO
Portland|Trail Blazers|POR
Sacramento|Kings|SAC
San Antonio|Spurs|SAS,SA
Toronto|Raptors|TOR
Utah|Jazz|UTA
Washington|Wizards|WAS""",
    "NFL": """Arizona|Cardinals|ARI
Atlanta|Falcons|ATL
Baltimore|Ravens|BAL
Buffalo|Bills|BUF
Carolina|Panthers|CAR
Chicago|Bears|CHI
Cincinnati|Bengals|CIN
Cleveland|Browns|CLE
Dallas|Cowboys|DAL
Denver|Broncos|DEN
Detroit|Lions|DET
Green Bay|Packers|GB
Houston|Texans|HOU
Indianapolis|Colts|IND
Jacksonville|Jaguars|JAX,JAC
Kansas City|Chiefs|KC
Las Vegas|Raiders|LV
Los Angeles|Chargers|LAC
Los Angeles|Rams|LAR,LA
Miami|Dolphins|MIA
Minnesota|Vikings|MIN
New England|Patriots|NE
New Orleans|Saints|NO
New York|Giants|NYG
New York|Jets|NYJ
Philadelphia|Eagles|PHI
Pittsburgh|Steelers|PIT
San Francisco|49ers|SF
Seattle|Seahawks|SEA
Tampa Bay|Buccaneers|TB
Tennessee|Titans|TEN
Washington|Commanders|WAS,WSH""",
    "MLB": """Arizona|Diamondbacks|ARI,AZ
Atlanta|Braves|ATL
Baltimore|Orioles|BAL
Boston|Red Sox|BOS
Chicago|Cubs|CHC
Chicago|White Sox|CWS,CHW
Cincinnati|Reds|CIN
Cleveland|Guardians|CLE
Colorado|Rockies|COL
Detroit|Tigers|DET
Houston|Astros|HOU
Kansas City|Royals|KC
Los Angeles|Angels|LAA
Los Angeles|Dodgers|LAD
Miami|Marlins|MIA
Milwaukee|Brewers|MIL
Minnesota|Twins|MIN
New York|Mets|NYM
New York|Yankees|NYY
Sacramento|Athletics|ATH,OAK
Philadelphia|Phillies|PHI
Pittsburgh|Pirates|PIT
San Diego|Padres|SD
San Francisco|Giants|SF
Seattle|Mariners|SEA
St. Louis|Cardinals|STL
Tampa Bay|Rays|TB
Texas|Rangers|TEX
Toronto|Blue Jays|TOR
Washington|Nationals|WSH,WAS""",
    "NHL": """Anaheim|Ducks|ANA
Boston|Bruins|BOS
Buffalo|Sabres|BUF
Calgary|Flames|CGY
Carolina|Hurricanes|CAR
Chicago|Blackhawks|CHI
Colorado|Avalanche|COL
Columbus|Blue Jackets|CBJ
Dallas|Stars|DAL
Detroit|Red Wings|DET
Edmonton|Oilers|EDM
Florida|Panthers|FLA
Los Angeles|Kings|LAK,LA
Minnesota|Wild|MIN
Montreal|Canadiens|MTL
Nashville|Predators|NSH
New Jersey|Devils|NJD,NJ
New York|Islanders|NYI
New York|Rangers|NYR
Ottawa|Senators|OTT
Philadelphia|Flyers|PHI
Pittsburgh|Penguins|PIT
San Jose|Sharks|SJS,SJ
Seattle|Kraken|SEA
St. Louis|Blues|STL
Tampa Bay|Lightning|TBL,TB
Toronto|Maple Leafs|TOR
Utah|Mammoth|UTA
Vancouver|Canucks|VAN
Vegas|Golden Knights|VGK
Washington|Capitals|WSH,WAS
Winnipeg|Jets|WPG""",
}

_ALIASES = {"76ers": ["sixers"], "Athletics": ["a's"], "Golden State": ["gs"]}


@dataclass(frozen=True)
class Team:
    league: str
    city: str
    nickname: str
    abbrs: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.league}:{self.abbrs[0]}"

    @property
    def name(self) -> str:
        return f"{self.city} {self.nickname}"


def _load() -> dict[str, list[Team]]:
    leagues: dict[str, list[Team]] = {}
    for league, block in _TEAMS.items():
        for line in block.strip().splitlines():
            city, nickname, abbrs = line.split("|")
            leagues.setdefault(league, []).append(
                Team(league, city, nickname, tuple(abbrs.split(",")))
            )
    return leagues


TEAMS = _load()
LEAGUES = tuple(TEAMS)


def _norm(text: str) -> str:
    text = text.casefold().replace("st.", "st").replace("’", "'")
    return " " + re.sub(r"[^a-z0-9']+", " ", text).strip() + " "


def _phrases(team: Team, league_teams: list[Team]) -> list[str]:
    """Names that identify this team uniquely inside its league."""
    phrases = [f"{team.city} {team.nickname}", team.nickname]
    phrases += _ALIASES.get(team.nickname, []) + _ALIASES.get(team.city, [])
    if sum(t.city == team.city for t in league_teams) == 1:
        phrases.append(team.city)
    elif sum(
        t.city == team.city and t.nickname[0] == team.nickname[0] for t in league_teams
    ) == 1:
        phrases.append(f"{team.city} {team.nickname[0]}")  # Kalshi style: "Los Angeles L"
    return [_norm(p) for p in phrases]


def teams_in(text: str | None, league: str) -> list[Team]:
    """Teams named in free text, in order of first appearance."""
    hay = _norm(text or "")
    found: list[tuple[int, Team]] = []
    for team in TEAMS.get(league, []):
        positions = [hay.find(p) for p in _phrases(team, TEAMS[league])]
        positions = [p for p in positions if p >= 0]
        if positions:
            found.append((min(positions), team))
    return [t for _, t in sorted(found, key=lambda x: x[0])]


@lru_cache(maxsize=50_000)
def team_by_label(label: str | None, league: str) -> Team | None:
    """Resolve one outcome label ('Lakers', 'Los Angeles L', 'LAL')."""
    if not label:
        return None
    raw = label.strip()
    for team in TEAMS.get(league, []):
        if raw.upper() in team.abbrs:
            return team
    named = teams_in(raw, league)
    if len(named) == 1:
        return named[0]
    # "Los Angeles L" style: shared city plus the nickname's first letter.
    match = re.fullmatch(r"(.+?)\s+([A-Za-z])", raw)
    if match:
        city, letter = match.group(1).casefold(), match.group(2).casefold()
        options = [
            t for t in TEAMS.get(league, [])
            if t.city.casefold() == city and t.nickname.casefold().startswith(letter)
        ]
        if len(options) == 1:
            return options[0]
    return None


TIE = "TIE"
_US_TABLE_SERIES = {"KXNBA": "NBA", "KXNFL": "NFL", "KXMLB": "MLB", "KXNHL": "NHL"}
_POLY_US = {"nba": "NBA", "nfl": "NFL", "mlb": "MLB", "nhl": "NHL"}
# KXNBAGAME-26DEC16LACCHA / KXNBASPREAD-26DEC13HOUCHI / KXEPLTOTAL-26DEC19LFCTOT:
# base (league), kind, date, and a game code shared by a game's events.
KALSHI_EVENT = re.compile(
    r"^(KX[A-Z0-9]*?)(GAME|MATCH|TEAMTOTAL|SPREAD|TOTAL)-(\d{2})([A-Z]{3})(\d{2})(\w*)$"
)
_KINDS = {"GAME": "moneyline", "MATCH": "moneyline", "SPREAD": "spread", "TOTAL": "total",
          "TEAMTOTAL": "team_total"}
_POLY_KINDS = {
    "moneyline": "moneyline", "spreads": "spread", "totals": "total", "team_totals": "team_total",
    # Periods: both venues count only that period's points, overtime excluded
    # (rules checked 2026-12-15). Period winners are left out: Kalshi has a tie
    # outcome. 2H / 4Q are left out: whether overtime counts is not stated alike.
    "first_half_spreads": "1H:spread", "first_half_totals": "1H:total",
    "first_half_team_totals": "1H:team_total",
    "q1_spreads": "1Q:spread", "q2_spreads": "2Q:spread", "q3_spreads": "3Q:spread",
    "q1_totals": "1Q:total", "q2_totals": "2Q:total", "q3_totals": "3Q:total",
}
_PAIRED_PERIODS = {"1H", "1Q", "2Q", "3Q"}
OVER, UNDER = "OVER", "UNDER"
_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1
)}
# Kalshi series that end in GAME/MATCH but are not "who wins this game".
_PERIOD = re.compile(r"(1H|2H|[1-4]Q|[1-3]P|F5|1ST|HALF)$")
_NOT_MONEYLINE = ("EXACT", "SERIESGAME", "GAMES", "MATCHUP", "GAME7", "ALLSTAR", "CELEBRITY")
_STOP = {
    "fc", "afc", "cf", "sc", "ac", "cd", "club", "the", "de", "fk", "sk", "bk", "if",
    "sv", "ssc", "ca", "cp", "sd", "ud", "rc", "rcd", "vfb", "vfl", "tsg", "us", "as",
    "and", "bc", "hc",
}
# A reserve, youth or women's side is a different team from the senior side.
_SQUAD = {"b": "b", "ii": "b", "w": "women", "women": "women", "u17": "u17", "u18": "u18",
          "u19": "u19", "u20": "u20", "u21": "u21", "u23": "u23", "reserves": "b"}


def _is_tie(label: str | None) -> bool:
    low = (label or "").strip().casefold()
    return low in {"tie", "draw"} or low.startswith("draw ")


@dataclass(frozen=True)
class GameInfo:
    sport: str                 # Kalshi series or Polymarket league prefix
    teams: tuple[str, str]     # participants as the venue writes them
    game_date: date
    yes: str                   # what pays YES: a participant, TIE, OVER or UNDER
    two_way: bool              # one market, outcomes = the two teams (YES = teams[0] side)
    has_draw: bool             # a draw is a possible result
    us_league: str | None = None
    kind: str = "moneyline"    # [period:]moneyline | spread (yes wins by > line) | total | team_total
    line: Decimal | None = None
    team: str | None = None    # team_total: whose points

    @property
    def base_kind(self) -> str:
        return self.kind.rpartition(":")[2]

    def __repr__(self) -> str:
        line = f" {self.kind} {self.line}" if self.kind != "moneyline" else ""
        return (f"{self.sport} {self.teams[0]} vs {self.teams[1]} {self.game_date}{line} "
                f"YES={self.yes}{' 3-way' if self.has_draw else ''}")


# Same team, spelled differently on the two venues (lowercase words, punctuation as
# spaces). Each entry was checked by hand against a live game; keep them exact names,
# never one word that could fit another team ("boston" fits BU and Boston College).
_ALIASES = {
    # US college
    "nc st": "north carolina state", "uc san diego": "california san diego",
    "university at albany": "albany", "umass lowell": "massachusetts lowell",
    "ut rio grande valley": "texas rio grande valley", "miami fl": "miami",
    "cal state bakersfield": "bakersfield", "cal state northridge": "csun",
    "queens university": "queens", "tennessee martin": "ut martin",
    "detroit mercy": "detroit", "boston university": "boston terriers",
    "bowie st": "bowie state", "park university gilbert": "park gilbert",
    "virginia lynchburg": "vu of lynchburg", "nicholls st": "nicholls",
    "hawai i": "hawaii",
    # soccer
    "al": "el", "al ahly egy": "el ahly", "montakhab suez petrojet": "petrojet",
    "abo qair semads": "abo qir semad", "sport lisboa e benfica": "sl benfica",
    "vicente barcelos": "gil vicente", "munchen": "munich",
    "celta de vigo": "celta vigo", "deportivo de la coruna": "deportivo coruna",
    "deportivo a coruna": "deportivo coruna", "h petah tikva": "hapoel petah tikva",
    # basketball and hockey
    "ehc red bull munich": "red bull munich", "fischtown pinguins": "bremerhaven",
    "hc sparta praha": "sparta prague", "hc energie karlovy vary": "karlovy vary",
    "tbb trier": "gladiators trier", "kk buducnost voli": "buducnost podgorica",
    "kalpa kuopio": "kalpa", "chalon sur saone": "elan chalon", "cb murcia": "ucam murcia",
    "forca lleida ce": "ilerna lleida", "basquet coruna": "cb coruna",
    "cb breogan lugo": "cb breogan", "new zealandbreakers": "new zealand breakers",
    "south east melbourne phoenix": "se melbourne phoenix", "obera tc": "obera tenis club",
    "instituto cordoba": "ia central cordoba",
}
_ALIAS_RE = re.compile(r"\b(" + "|".join(sorted(map(re.escape, _ALIASES), key=len, reverse=True)) + r")\b")


@lru_cache(maxsize=200_000)
def name_tokens(name: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = text.casefold().replace("&", " ").replace("st.", "st")
    text = " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())
    text = _ALIAS_RE.sub(lambda m: _ALIASES[m.group(1)], text)  # munchen -> munich first
    text = _ALIAS_RE.sub(lambda m: _ALIASES[m.group(1)], text)
    tokens = text.split()
    if len(tokens) > 1 and tokens[-1] == "st":  # "Fresno St." = Fresno State ("St. John's" = Saint)
        tokens[-1] = "state"
    kept = tuple(t for t in tokens if t not in _STOP)
    return kept or tuple(tokens)


def _prefix_cover(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    return all(any(t == u or (len(t) >= 3 and u.startswith(t)) for u in long) for t in short)


@lru_cache(maxsize=500_000)
def names_match(a: str, b: str, us_league: str | None = None) -> bool:
    """Same participant? 'Man City'~'Manchester City', 'Leeds'~'Leeds United FC'.
    US leagues also resolve city vs nickname ('Chicago' ~ 'Bulls') via tables.
    Translated or local names ('Munich' vs 'München') go through _ALIASES."""
    if us_league:
        ta, tb = team_by_label(a, us_league), team_by_label(b, us_league)
        if ta and tb:
            return ta == tb
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    if ("state" in ta) != ("state" in tb):
        return False  # Iowa vs Iowa State, Michigan vs Michigan State: different schools
    squad_a = {_SQUAD[t] for t in ta[1:] if t in _SQUAD}
    squad_b = {_SQUAD[t] for t in tb[1:] if t in _SQUAD}
    if squad_a != squad_b:
        return False  # Sporting CP vs Sporting CP B, Arsenal vs Arsenal Women
    ta = tuple(t for t in ta if t not in _SQUAD) or ta
    tb = tuple(t for t in tb if t not in _SQUAD) or tb
    if len(ta) == len(tb):  # same length: either order ("Stade Brest 29" ~ "Stade Brestois 29")
        return _cover(ta, tb) or _cover(tb, ta)
    return _cover(ta, tb) if len(ta) < len(tb) else _cover(tb, ta)


def _cover(short: tuple[str, ...], long: tuple[str, ...]) -> bool:
    if _prefix_cover(short, long):
        return True
    # Single-letter disambiguators ("Los Angeles C"): city tokens + initial.
    if len(short) >= 2 and len(short[-1]) == 1:
        head, initial = short[:-1], short[-1]
        rest = [u for u in long if u not in head]
        return _prefix_cover(head, long) and any(u.startswith(initial) for u in rest)
    return False


@lru_cache(maxsize=200_000)
def name_keys(name: str, us_league: str | None = None) -> frozenset:
    """Index keys: names_match(a, b) implies name_keys(a) & name_keys(b) when
    both use the same league (shared token prefix, or the same US team)."""
    keys: set = {t[:3] for t in name_tokens(name)}
    if us_league and (team := team_by_label(name, us_league)):
        keys.add(("us", team.key))
    return frozenset(keys)


def kalshi_event(event_id: str | None) -> tuple[str, str, date, str] | None:
    """(league base, kind, date, game code) for a Kalshi game/spread/total event."""
    match = KALSHI_EVENT.match((event_id or "").upper())
    if not match:
        return None
    base, kind, yy, mon, dd, code = match.groups()
    if mon not in _MONTHS or any(tag in base + kind for tag in _NOT_MONEYLINE):
        return None
    kind = _KINDS[kind]
    if period := _PERIOD.search(base):
        # KXNFL1HSPREAD: league KXNFL, first-half spread. Never paired with
        # full-game markets; only periods both venues define alike.
        if kind == "moneyline" or period.group(1) not in _PAIRED_PERIODS:
            return None
        base, kind = base[:period.start()], f"{period.group(1)}:{kind}"
    return base, kind, date(2000 + int(yy), _MONTHS[mon], int(dd)), f"{yy}{mon}{dd}{code}"


def kalshi_game(market: NormalizedMarket, participants: tuple[str, ...], has_draw: bool) -> GameInfo | None:
    """participants: the game's two outcome labels (from its moneyline event)."""
    parsed = kalshi_event(market.event_id or market.market_id)
    if not parsed or len(participants) != 2:
        return None
    base, kind, game_date, _ = parsed
    us = _US_TABLE_SERIES.get(base)
    teams = (participants[0], participants[1])
    label = market.yes_label or ""
    if kind == "moneyline":
        yes = TIE if _is_tie(label) else (label or None)
        if yes is None or (yes != TIE and yes not in participants):
            return None
        return GameInfo(base, teams, game_date, yes, False, has_draw, us)
    if market.floor_strike is None:
        return None
    base_kind = kind.rpartition(":")[2]
    team = None
    if base_kind == "spread":  # "Houston wins by over 8.5 points"
        name = re.split(r"\s+wins\s+by", label, maxsplit=1, flags=re.I)[0]
        yes = pick_team(name, teams, us)
    elif base_kind == "team_total":  # "Chicago over 7.5 points"
        name, _, rest = label.partition(" over ")
        team = pick_team(name, teams, us)
        yes = OVER if team and rest else None
    else:  # "Over 252.5 points"
        yes = OVER if label.strip().casefold().startswith("over") else None
    if yes is None:
        return None
    return GameInfo(base, teams, game_date, yes, False, False, us, kind, market.floor_strike, team)


_VS_TITLE = re.compile(r"^(.+?)\s+vs\.?\s+(.+?)(?:\s*\(W\))?(?::.*)?$")


def _poly_teams(market: NormalizedMarket, us: str | None) -> tuple[str, str]:
    """Participants, unless they are nicknames only: college football lists
    ['Jaguars', 'Bulldogs'] while titles and outcomes say 'South Alabama vs.
    Fresno State' (Kalshi: 'South Alabama', 'Fresno St.'). Then the named teams
    from the title (or the outcomes) are used."""
    teams = (market.participants[0], market.participants[1])
    named = None
    if match := _VS_TITLE.match(market.title or ""):
        named = (match.group(1).strip(), match.group(2).strip())
    elif len(market.outcomes) == 2 and not {o.casefold() for o in market.outcomes} & {"yes", "no", "over", "under"}:
        named = (market.outcomes[0], market.outcomes[1])
    if named and not any(names_match(n, t, us) for n in named for t in teams):
        return named
    return teams


def polymarket_game(market: NormalizedMarket) -> GameInfo | None:
    kind = _POLY_KINDS.get(market.sports_type or "")
    if kind is None or len(market.participants) != 2 or not market.game_start:
        return None
    sport = (market.slug or "").split("-", 1)[0]
    us = _POLY_US.get(sport)
    teams = _poly_teams(market, us)
    game_date = market.game_start.astimezone(EASTERN).date()
    base_kind = kind.rpartition(":")[2]
    if base_kind == "team_total":  # "49ers Team Total: O/U 10.5", outcomes Over/Under
        name = re.split(r"\s+team\s+total", market.title or "", maxsplit=1, flags=re.I)[0]
        team = pick_team(name, teams, us)
        first = (market.yes_label or "").strip().casefold()
        yes = OVER if first == "over" else UNDER if first == "under" else None
        if team is None or yes is None or market.line is None:
            return None
        return GameInfo(sport, teams, game_date, yes, True, False, us, kind, market.line, team)
    if base_kind == "spread":
        # "Spread: Hornets (-2.5)", outcomes [Hornets, Bulls]: Hornets win by > 2.5.
        if market.line is None or market.line >= 0 or not market.yes_label:
            return None  # an underdog "+line" has no Kalshi equivalent
        yes = pick_team(market.yes_label, teams, us)
        if yes is None:
            return None
        return GameInfo(sport, teams, game_date, yes, True, False, us, kind, -market.line)
    if base_kind == "total":
        first = (market.yes_label or "").strip().casefold()
        yes = OVER if first == "over" else UNDER if first == "under" else None
        if yes is None or market.line is None:
            return None
        return GameInfo(sport, teams, game_date, yes, True, False, us, kind, market.line)
    if market.yes_label:  # named outcomes: team vs team, YES = first outcome
        yes = pick_team(market.yes_label, teams, us)
        if yes is None:
            return None
        return GameInfo(sport, teams, game_date, yes, True, False, us)
    label = market.group_label or ""
    if _is_tie(label):
        return GameInfo(sport, teams, game_date, TIE, False, True, us)
    yes = pick_team(label, teams, us)
    if yes is None:
        return None
    return GameInfo(sport, teams, game_date, yes, False, True, us)


# ---- player props -------------------------------------------------------
# Kalshi: event KX<LEAGUE><STAT>-<date><game>, title "Jordan Love: 400+ passing
# yards", floor_strike 399.5, YES = 400 or more. Polymarket: "Joe Burrow: Passing
# Yards O/U 174.5" (Over/Under or Yes/No outcomes, Yes = more than the line) and
# threshold markets ("Chase Brown: Anytime Touchdown" = 1+). Both resolve No/Under
# when the player does not play (rules checked live 2026-12-13).
KALSHI_PROP = re.compile(
    r"^(KX[A-Z0-9]*?)(PASSYDS|RECYDS|RSHYDS|PASSTD|PTS|REB|AST|3PT|STL|BLK|REC|TD|GOAL)"
    r"-(\d{2})([A-Z]{3})(\d{2})(\w*)$"
)
_POLY_PROP = {
    "points": "PTS", "rebounds": "REB", "assists": "AST", "threes": "3PT",
    "steals": "STL", "blocks": "BLK", "passing_yards": "PASSYDS",
    "receiving_yards": "RECYDS", "rushing_yards": "RSHYDS", "receptions": "REC",
    "passing_touchdowns": "PASSTD", "anytime_touchdowns": "TD",
    "two_plus_touchdowns": "TD", "soccer_anytime_goalscorer": "GOAL",
    "soccer_player_goals": "GOAL",
}
_THRESHOLD_LINE = {  # Polymarket threshold props without a line: "N or more" = N - 0.5
    "anytime_touchdowns": Decimal("0.5"), "two_plus_touchdowns": Decimal("1.5"),
    "soccer_anytime_goalscorer": Decimal("0.5"),
}
_NAME_SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}


@lru_cache(maxsize=100_000)
def player_key(name: str) -> str:
    """'Ja'Marr Chase Jr.' -> 'jamarr chase'. Exact after normalising, no fuzz."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()
    text = re.sub(r"['’.]", "", text)
    tokens = [t for t in re.sub(r"[^a-z0-9]+", " ", text).split() if t not in _NAME_SUFFIX]
    return " ".join(tokens)


def kalshi_prop_event(event_id: str | None) -> tuple[str, str, date, str] | None:
    """(league base, stat, date, game code) for a Kalshi player-prop event."""
    match = KALSHI_PROP.match((event_id or "").upper())
    if not match:
        return None
    base, stat, yy, mon, dd, code = match.groups()
    if mon not in _MONTHS or _PERIOD.search(base):
        return None
    return base, stat, date(2000 + int(yy), _MONTHS[mon], int(dd)), f"{yy}{mon}{dd}{code}"


def kalshi_prop(market: NormalizedMarket, participants: tuple[str, ...], has_draw: bool) -> GameInfo | None:
    parsed = kalshi_prop_event(market.event_id)
    if not parsed or len(participants) != 2 or market.floor_strike is None:
        return None
    base, stat, game_date, _ = parsed
    player, sep, rest = (market.title or "").partition(":")
    if not sep or not re.match(r"\s*\d+\+", rest) or not player_key(player):
        return None  # only "Name: N+ stat" ladders pair with Over/Under
    kind = f"prop:{stat}:{player_key(player)}"
    return GameInfo(base, (participants[0], participants[1]), game_date, OVER, False,
                    has_draw, _US_TABLE_SERIES.get(base), kind, market.floor_strike)


def polymarket_prop(market: NormalizedMarket) -> GameInfo | None:
    stat = _POLY_PROP.get(market.sports_type or "")
    if stat is None or len(market.participants) != 2 or not market.game_start:
        return None
    player, sep, rest = (market.title or "").partition(":")
    if not sep or not player_key(player):
        return None
    line = market.line if market.line is not None else _THRESHOLD_LINE.get(market.sports_type)
    if line is None:
        plus = re.match(r"\s*(\d+)\+", rest)  # "Davide Frattesi: 2+ goals"
        line = Decimal(plus.group(1)) - Decimal("0.5") if plus else None
    first = (market.yes_label or "yes").strip().casefold()
    yes = OVER if first in ("yes", "over") else UNDER if first == "under" else None
    if line is None or yes is None:
        return None
    sport = (market.slug or "").split("-", 1)[0]
    return GameInfo(sport, (market.participants[0], market.participants[1]),
                    market.game_start.astimezone(EASTERN).date(), yes, True, False,
                    _POLY_US.get(sport), f"prop:{stat}:{player_key(player)}", line)


def same_teams(k: GameInfo, p: GameInfo) -> bool:
    us = k.us_league or p.us_league
    (a, b), (x, y) = k.teams, p.teams
    return (names_match(a, x, us) and names_match(b, y, us)) or (
        names_match(a, y, us) and names_match(b, x, us)
    )


def _lead(a: str, b: str) -> int:
    """Where the shorter name starts inside the longer one (0 = at the front)."""
    ta, tb = name_tokens(a), name_tokens(b)
    short, long = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return next((i for i, u in enumerate(long) if u.startswith(short[0])), len(long)) if short else 99


def pick_team(name: str | None, teams, us: str | None = None) -> str | None:
    """The one participant `name` refers to. In Espanyol vs Barcelona, "FC Barcelona"
    and "RCD Espanyol de Barcelona" fit both: the name that starts alike wins."""
    found = [t for t in teams if names_match(name or "", t, us)]
    if len(found) > 1:
        exact = [t for t in found if name_tokens(t) == name_tokens(name or "")]
        if exact:
            found = exact
        else:  # starts alike first, then the more specific name ("Tokyo V" over "FC Tokyo")
            rank = lambda t: (_lead(name or "", t), -len(name_tokens(t)))
            best = min(rank(t) for t in found)
            found = [t for t in found if rank(t) == best]
    return found[0] if len(found) == 1 else None


def _is_team(k: GameInfo, name: str, label: str, us: str | None) -> bool:
    """Kalshi team `name` and Polymarket `label` are the same side of this game."""
    team = pick_team(label, k.teams, us)
    return team is not None and team == pick_team(name, k.teams, us)


def pair_polarity(k: GameInfo, p: GameInfo) -> tuple[str | None, str]:
    """('same'|'inverted', reason) when the YES outcomes line up, else (None, reason)."""
    if abs((k.game_date - p.game_date).days) > 1:
        return None, f"Different game dates: {k.game_date} vs {p.game_date}"
    if not same_teams(k, p):
        return None, f"Different participants: {k.teams} vs {p.teams}"
    if k.kind != p.kind:
        return None, f"Different market types: {k.kind} vs {p.kind}"
    us = k.us_league or p.us_league
    if k.kind != "moneyline":
        if k.line != p.line:
            return None, f"Different lines: {k.line} vs {p.line}"
        if k.base_kind == "team_total" and not _is_team(k, k.team or "", p.team or "", us):
            return None, f"Different teams' totals: {k.team} vs {p.team}"
        if k.base_kind in ("total", "team_total") or k.kind.startswith("prop:"):
            pol = "same" if k.yes == p.yes else "inverted"
            return pol, f"Kalshi YES = {k.yes} {k.line}; Polymarket first outcome = {p.yes} {p.line}"
        if _is_team(k, k.yes, p.yes, us):
            return "same", f"Both pay YES if {k.yes} wins by more than {k.line}"
        return None, f"Different spread sides: {k.yes} vs {p.yes}"
    if k.has_draw != p.has_draw:
        return None, "One venue offers a draw, the other does not (settlement differs)"
    if k.yes == TIE or p.yes == TIE:
        return ("same", "Both pay YES on a draw") if k.yes == p.yes else (
            None, "Draw market vs team market")
    if _is_team(k, k.yes, p.yes, us):
        return "same", f"Both pay YES if {k.yes} wins"
    if p.two_way and not k.has_draw:
        return "inverted", f"Kalshi YES = {k.yes} wins = Polymarket NO (first outcome {p.yes})"
    return None, f"Different outcomes: {k.yes} vs {p.yes}"
