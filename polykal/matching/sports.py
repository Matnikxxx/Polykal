"""Sports game (moneyline) identification for cross-venue matching.

A sports market is reduced to: league, the two teams, the local game date and
the team whose win pays YES. Two markets are the same contract only when all
of these agree. Anything that cannot be resolved returns None (no match).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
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


@dataclass(frozen=True)
class GameInfo:
    league: str
    teams: frozenset[str]  # team keys
    game_date: date
    yes_team: str  # team key whose win pays YES
    names: tuple[str, ...]

    @property
    def game_key(self) -> tuple[str, frozenset[str], date]:
        return (self.league, self.teams, self.game_date)


_KALSHI_SERIES = re.compile(r"^KX(NBA|NFL|MLB|NHL)GAME-(\d{2})([A-Z]{3})(\d{2})")
_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1
)}
_SLUG = re.compile(r"^(nba|nfl|mlb|nhl)-.*?(\d{4})-(\d{2})-(\d{2})")


def _kalshi_game(market: NormalizedMarket) -> GameInfo | None:
    ticker = (market.event_id or market.market_id or "").upper()
    match = _KALSHI_SERIES.match(ticker)
    if not match:
        return None
    league, yy, mon, dd = match.groups()
    if mon not in _MONTHS:
        return None
    game_date = date(2000 + int(yy), _MONTHS[mon], int(dd))
    teams = teams_in(market.title, league)
    if len(teams) != 2:
        return None
    # YES team: yes_label (Kalshi yes_sub_title), else the ticker suffix.
    yes = team_by_label(market.yes_label, league)
    if yes is None:
        yes = team_by_label(market.market_id.rsplit("-", 1)[-1], league)
    if yes is None or yes not in teams:
        return None
    return GameInfo(
        league, frozenset(t.key for t in teams), game_date, yes.key,
        tuple(t.name for t in teams),
    )


def _polymarket_game(market: NormalizedMarket) -> GameInfo | None:
    slug = (market.slug or "").casefold()
    match = _SLUG.match(slug)
    leagues = [match.group(1).upper()] if match else list(LEAGUES)
    candidates: list[GameInfo] = []
    for league in leagues:
        yes = team_by_label(market.yes_label, league)
        no = team_by_label(market.no_label, league)
        if not yes or not no or yes == no:
            continue
        if match:
            game_date = date(int(match.group(2)), int(match.group(3)), int(match.group(4)))
        elif market.effective_close:
            game_date = market.effective_close.astimezone(EASTERN).date()
        else:
            continue
        candidates.append(GameInfo(
            league, frozenset({yes.key, no.key}), game_date, yes.key, (yes.name, no.name),
        ))
    # Nicknames shared across leagues (Giants, Cardinals...) stay unresolved.
    return candidates[0] if len(candidates) == 1 else None


def game_info(market: NormalizedMarket) -> GameInfo | None:
    if market.venue is Venue.KALSHI:
        return _kalshi_game(market)
    return _polymarket_game(market)
