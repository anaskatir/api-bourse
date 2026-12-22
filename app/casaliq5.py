"""Moteurs Casa liquide, 5 séances. Aucun appel au ZIP ici.

Contrat 37b20c8, avenant 69f8340, erratum sur le trim d'un titre unique.
Le lancement sur le ZIP passe par `execute_protocol`, qui refuse un second
appel. Ne pas l'appeler avant l'ordre explicite du premier run.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from app.indicators import rsi_wilder

FEE_PRIMARY = 0.0045
FEE_STRESS = 0.0065
CAPITAL = 8300.0
TICKET = 2905.0  # 35 % de 8 300
CASH_FLOOR_PCT = 0.18
MAX_POSITIONS = 3
HOLD_SESSIONS = 5
RSI_ENTRY = 10.0
RSI_EXIT = 60.0
MIN_MEDIANE = TICKET / 0.03  # 2 905 <= 3 % × médiane
LOOKBACK_MEDIAN = 40
MEDIAN_NEED = 20
EXPECTED_ZIP_SHA256 = "c9cc8888fec542a2aafc6d2a2458c88508ea7761f18b422c8f1aa4e02e0ef1be"

SOUS_PERIODES: tuple[tuple[str, date, date], ...] = (
    ("S1", date(2012, 3, 26), date(2015, 9, 26)),
    ("S2", date(2015, 9, 27), date(2019, 3, 26)),
    ("S3", date(2019, 3, 27), date(2022, 9, 26)),
    ("S4", date(2022, 9, 27), date(2026, 3, 27)),
)


class Casaliq5LockError(RuntimeError):
    pass


@dataclass(frozen=True)
class Bar:
    jour: date
    ouverture: float | None
    cloture: float
    volume: float | None


@dataclass(frozen=True)
class Trade:
    ticker: str
    side: str
    signal: date | None
    fill: date
    prix: float
    frais: float
    quantite: float
    raison: str


@dataclass(frozen=True)
class NavJour:
    jour: date
    nav: float
    cash: float
    titres: tuple[tuple[str, float], ...]


@dataclass
class TickerResult:
    ticker: str
    variante: str
    trades: list[Trade] = field(default_factory=list)
    nav: list[NavJour] = field(default_factory=list)
    cash_fin: float = 1.0
    performance_pct: float = 0.0
    n_entrees: int = 0


@dataclass
class PortResult:
    variante: str
    trades: list[Trade] = field(default_factory=list)
    nav: list[NavJour] = field(default_factory=list)
    cash_fin: float = CAPITAL
    nav_fin: float = CAPITAL


def volume_ok(bar: Bar) -> bool:
    return bar.volume is not None and bar.volume > 0


def prix_exec(bar: Bar) -> float | None:
    if bar.ouverture is not None and bar.ouverture > 0:
        return float(bar.ouverture)
    if bar.cloture > 0:
        return float(bar.cloture)
    return None


def rsi2_closes(closes: list[float]) -> list[float | None]:
    """Wilder période 2, identique à rsi_wilder(close, period=2)."""
    import pandas as pd

    serie = rsi_wilder(pd.Series(closes, dtype=float), period=2)
    out: list[float | None] = []
    for valeur in serie:
        if valeur != valeur:  # NaN
            out.append(None)
        else:
            out.append(float(valeur))
    return out


def turnover(bar: Bar) -> float | None:
    if not volume_ok(bar) or bar.cloture <= 0:
        return None
    return float(bar.volume) * float(bar.cloture)


def mediane_20(bars: list[Bar], j: int) -> float | None:
    """Médiane des 20 turnovers > 0 parmi j-1 … j-40. La barre j est exclue."""
    if j <= 0:
        return None
    debut = max(0, j - LOOKBACK_MEDIAN)
    valeurs = []
    for i in range(j - 1, debut - 1, -1):
        t = turnover(bars[i])
        if t is not None:
            valeurs.append(t)
        if len(valeurs) == MEDIAN_NEED:
            break
    if len(valeurs) < MEDIAN_NEED:
        return None
    valeurs.sort()
    milieu = MEDIAN_NEED // 2
    if MEDIAN_NEED % 2:
        return valeurs[milieu]
    return (valeurs[milieu - 1] + valeurs[milieu]) / 2.0


def liquide(bars: list[Bar], j: int) -> bool:
    med = mediane_20(bars, j)
    return med is not None and TICKET <= 0.03 * med


def trim_quantite(qty: float, close_j: float, prix: float) -> float:
    """0 si le seuil n'est pas franchi, ou si la cible ne vend rien (erratum)."""
    if qty <= 0 or close_j <= 0 or not (qty * close_j > TICKET):
        return 0.0
    if prix <= 0:
        return 0.0
    cible = max(1, math.floor(TICKET / prix))
    if cible >= qty:
        return 0.0
    vente = qty - cible
    if vente < 1:
        return 0.0
    return float(vente)


@dataclass(frozen=True)
class Candidat:
    ticker: str
    rsi: float
    mediane: float


def choisir_achat(candidats: list[Candidat]) -> Candidat | None:
    if not candidats:
        return None
    return sorted(candidats, key=lambda c: (c.rsi, -c.mediane, c.ticker))[0]


def _frais(notionnel: float, fee: float) -> float:
    return notionnel * fee


def run_ticker(ticker: str, bars: list[Bar], variante: str, fee: float = FEE_PRIMARY) -> TickerResult:
    """100 % investi ou cash. Signaux à la clôture, fills au T+1."""
    if variante not in {"A", "B", "C", "D"}:
        raise ValueError(variante)
    n = len(bars)
    closes = [b.cloture for b in bars]
    rsi = rsi2_closes(closes) if n else []
    res = TickerResult(ticker=ticker, variante=variante)
    cash = 1.0
    shares = 0.0
    in_pos = False
    sessions = 0
    entry_i: int | None = None
    pending_entry: int | None = None
    pending_exit: int | None = None
    signal_entry: date | None = None
    signal_exit: date | None = None
    exit_raison = ""

    def _vendre(i: int, prix: float, raison: str, signal: date | None) -> None:
        nonlocal cash, shares, in_pos, sessions, entry_i
        frais = _frais(shares * prix, fee)
        cash = shares * prix * (1.0 - fee)
        res.trades.append(
            Trade(ticker, "sell", signal, bars[i].jour, prix, frais, shares, raison)
        )
        shares = 0.0
        in_pos = False
        sessions = 0
        entry_i = None

    def _acheter(i: int, prix: float, signal: date | None) -> None:
        nonlocal cash, shares, in_pos, sessions, entry_i
        frais = _frais(cash, fee)
        cash = cash * (1.0 - fee)
        shares = cash / prix
        cash = 0.0
        in_pos = True
        sessions = 1
        entry_i = i
        res.n_entrees += 1
        res.trades.append(
            Trade(ticker, "buy", signal, bars[i].jour, prix, frais, shares, "entree")
        )

    for i, bar in enumerate(bars):
        if pending_exit is not None and pending_exit == i and in_pos:
            if not volume_ok(bar):
                pending_exit = i + 1 if i + 1 < n else None
            else:
                prix = prix_exec(bar)
                if prix is None:
                    pending_exit = i + 1 if i + 1 < n else None
                else:
                    _vendre(i, prix, exit_raison, signal_exit)
                    pending_exit = None
        if pending_entry is not None and pending_entry == i and not in_pos:
            if not volume_ok(bar):
                pending_entry = None
                signal_entry = None
            else:
                prix = prix_exec(bar)
                if prix is None:
                    pending_entry = None
                    signal_entry = None
                else:
                    _acheter(i, prix, signal_entry)
                    pending_entry = None
        elif in_pos and entry_i is not None and i != entry_i:
            sessions += 1

        if volume_ok(bar) and rsi[i] is not None:
            if in_pos and pending_exit is None:
                temps = variante in {"C", "D"} and sessions >= HOLD_SESSIONS
                rsi_sort = float(rsi[i]) > RSI_EXIT
                if temps or rsi_sort:
                    pending_exit = i + 1 if i + 1 < n else None
                    signal_exit = bar.jour
                    exit_raison = "temps_5" if temps and not rsi_sort else "rsi_60"
                    if temps and rsi_sort:
                        exit_raison = "rsi_60"
            if (not in_pos) and pending_entry is None and float(rsi[i]) < RSI_ENTRY:
                if variante not in {"B", "D"} or liquide(bars, i):
                    if i + 1 < n:
                        pending_entry = i + 1
                        signal_entry = bar.jour

        mark = cash if not in_pos else shares * bar.cloture
        res.nav.append(NavJour(bar.jour, mark, cash, () if not in_pos else ((ticker, shares),)))

    if in_pos:
        idx = next((i for i in range(n - 1, -1, -1) if volume_ok(bars[i])), n - 1)
        prix = bars[idx].cloture
        _vendre(idx, prix, "fin_serie", None)
        if res.nav:
            dernier = res.nav[-1]
            res.nav[-1] = NavJour(dernier.jour, cash, cash, ())
    res.cash_fin = cash
    res.performance_pct = (cash - 1.0) * 100.0
    return res


@dataclass
class _Ligne:
    qty: float
    sessions: int
    vu: date


def run_portfolio(
    series: dict[str, list[Bar]],
    variante: str,
    fee: float = FEE_PRIMARY,
    positions: dict[str, float] | None = None,
    cash: float = CAPITAL,
) -> PortResult:
    """Livre 8 300 : 3 lignes, 35 %, 18 % de cash, un achat par séance, T+1."""
    if variante not in {"A", "B", "C", "D"}:
        raise ValueError(variante)
    index: dict[str, dict[date, int]] = {}
    rsi_map: dict[str, list[float | None]] = {}
    calendrier: set[date] = set()
    for ticker, bars in series.items():
        index[ticker] = {b.jour: i for i, b in enumerate(bars)}
        rsi_map[ticker] = rsi2_closes([b.cloture for b in bars])
        calendrier.update(index[ticker])
    jours = sorted(calendrier)
    res = PortResult(variante=variante, cash_fin=cash)
    held: dict[str, _Ligne] = {
        t: _Ligne(qty=q, sessions=1, vu=jours[0] if jours else date.min)
        for t, q in (positions or {}).items()
        if q > 0
    }
    pending_exit: dict[str, tuple[date, date, str]] = {}
    pending_trim: dict[str, date] = {}
    pending_buy: tuple[str, date, date] | None = None
    cash_now = cash

    def barre(ticker: str, jour: date) -> Bar | None:
        i = index[ticker].get(jour)
        if i is None:
            return None
        return series[ticker][i]

    def suivant(ticker: str, jour: date) -> date | None:
        i = index[ticker].get(jour)
        if i is None or i + 1 >= len(series[ticker]):
            return None
        return series[ticker][i + 1].jour

    for jour in jours:
        vendus: set[str] = set()
        trim_effectif = False

        for ticker, (fill, signal, raison) in list(pending_exit.items()):
            if fill != jour or ticker not in held:
                continue
            bar = barre(ticker, jour)
            if bar is None or not volume_ok(bar) or prix_exec(bar) is None:
                nxt = suivant(ticker, jour) if bar is not None else None
                if nxt is not None:
                    pending_exit[ticker] = (nxt, signal, raison)
                continue
            prix = float(prix_exec(bar))
            qty = held[ticker].qty
            frais = _frais(qty * prix, fee)
            cash_now = round(cash_now + qty * prix - frais, 2)
            res.trades.append(Trade(ticker, "sell", signal, jour, prix, frais, qty, raison))
            del held[ticker]
            del pending_exit[ticker]
            vendus.add(ticker)

        for ticker, fill in list(pending_trim.items()):
            if fill != jour or ticker not in held:
                continue
            bar = barre(ticker, jour)
            if bar is None or not volume_ok(bar) or prix_exec(bar) is None:
                nxt = suivant(ticker, jour) if bar is not None else None
                if nxt is not None:
                    pending_trim[ticker] = nxt
                continue
            prix = float(prix_exec(bar))
            qty = held[ticker].qty
            vente = trim_quantite(qty, bar.cloture, prix)
            del pending_trim[ticker]
            if vente <= 0:
                continue
            frais = _frais(vente * prix, fee)
            cash_now = round(cash_now + vente * prix - frais, 2)
            held[ticker].qty = qty - vente
            res.trades.append(Trade(ticker, "sell", None, jour, prix, frais, vente, "trim"))
            trim_effectif = True
            if held[ticker].qty <= 0:
                del held[ticker]

        if pending_buy is not None:
            ticker, fill, signal = pending_buy
            if fill == jour:
                pending_buy = None
                bar = barre(ticker, jour)
                bloque = trim_effectif or ticker in vendus or ticker in held or len(held) >= MAX_POSITIONS
                if (not bloque) and bar is not None and volume_ok(bar) and prix_exec(bar) is not None:
                    prix = float(prix_exec(bar))
                    plancher = round(CAPITAL * CASH_FLOOR_PCT, 2)
                    dispo = max(0.0, cash_now - plancher)
                    par_cash = int(dispo // (prix * (1.0 + fee))) if prix > 0 else 0
                    par_cap = int(TICKET // (prix * (1.0 + fee))) if prix > 0 else 0
                    qty = min(par_cash, par_cap)
                    if qty >= 1:
                        frais = round(qty * prix * fee, 2)
                        cout = round(qty * prix + frais, 2)
                        if cash_now - cout >= plancher - 0.01:
                            cash_now = round(cash_now - cout, 2)
                            held[ticker] = _Ligne(qty=float(qty), sessions=1, vu=jour)
                            res.trades.append(
                                Trade(ticker, "buy", signal, jour, prix, frais, float(qty), "entree")
                            )

        titres = tuple(sorted((t, ligne.qty) for t, ligne in held.items()))
        nav = cash_now + sum(
            ligne.qty * series[t][index[t][jour]].cloture
            for t, ligne in held.items()
            if jour in index[t]
        )
        res.nav.append(NavJour(jour, nav, cash_now, titres))

        for ticker, ligne in held.items():
            if jour not in index[ticker]:
                continue
            if ligne.vu != jour:
                ligne.sessions += 1
                ligne.vu = jour
            bar = series[ticker][index[ticker][jour]]
            if not volume_ok(bar):
                continue
            valeur_rsi = rsi_map[ticker][index[ticker][jour]]
            if ticker in pending_exit:
                continue
            temps = variante in {"C", "D"} and ligne.sessions >= HOLD_SESSIONS
            rsi_sort = valeur_rsi is not None and valeur_rsi > RSI_EXIT
            if temps or rsi_sort:
                nxt = suivant(ticker, jour)
                if nxt is not None:
                    raison = "temps_5" if temps and not rsi_sort else "rsi_60"
                    pending_exit[ticker] = (nxt, jour, raison)
            if ligne.qty * bar.cloture > TICKET and ticker not in pending_trim and ticker not in pending_exit:
                nxt = suivant(ticker, jour)
                if nxt is not None:
                    pending_trim[ticker] = nxt

        if pending_buy is None and not trim_effectif and len(held) < MAX_POSITIONS:
            candidats: list[Candidat] = []
            for ticker, bars in series.items():
                if ticker in held or ticker in vendus or jour not in index[ticker]:
                    continue
                i = index[ticker][jour]
                bar = bars[i]
                if not volume_ok(bar):
                    continue
                valeur_rsi = rsi_map[ticker][i]
                if valeur_rsi is None or valeur_rsi >= RSI_ENTRY:
                    continue
                if variante in {"B", "D"} and not liquide(bars, i):
                    continue
                if suivant(ticker, jour) is None:
                    continue
                med = mediane_20(bars, i)
                candidats.append(Candidat(ticker, float(valeur_rsi), med if med is not None else -1.0))
            choix = choisir_achat(candidats)
            if choix is not None:
                nxt = suivant(choix.ticker, jour)
                if nxt is not None:
                    pending_buy = (choix.ticker, nxt, jour)

    res.cash_fin = cash_now
    res.nav_fin = res.nav[-1].nav if res.nav else cash_now
    return res


def annees_entre(debut: date, fin: date) -> float:
    return (fin - debut).days / 365.25


def cagr(nav_debut: float, nav_fin: float, debut: date, fin: date) -> float | None:
    duree = annees_entre(debut, fin)
    if duree <= 0 or nav_debut <= 0:
        return None
    if nav_fin <= 0:
        return -1.0
    return (nav_fin / nav_debut) ** (1.0 / duree) - 1.0


def cagr_portefeuille(nav_fin: float) -> float | None:
    return cagr(CAPITAL, nav_fin, date(2012, 3, 26), date(2026, 3, 27))


def cagr_masi(close_debut: float, close_fin: float) -> float | None:
    """Indice de prix, sans dividendes."""
    return cagr(close_debut, close_fin, date(2012, 3, 26), date(2026, 3, 27))


def cagr_titre(performance_pct: float, debut: date, fin: date) -> float:
    if annees_entre(debut, fin) <= 0:
        raise ValueError("années_t <= 0")
    if 1.0 + performance_pct / 100.0 <= 0:
        return -1.0
    return (1.0 + performance_pct / 100.0) ** (1.0 / annees_entre(debut, fin)) - 1.0


@dataclass(frozen=True)
class Tranche:
    nom: str
    compte: bool
    cagr_d: float | None
    cagr_a: float | None
    fills_d: int


def sous_periodes(
    nav_d: list[NavJour],
    nav_a: list[NavJour],
    fills_d: list[date],
) -> list[Tranche]:
    """Une tranche sans fill d'entrée D est un échec (compte=False)."""
    out: list[Tranche] = []
    for nom, debut, fin in SOUS_PERIODES:
        fills = [j for j in fills_d if debut <= j <= fin]
        d_rows = [n for n in nav_d if debut <= n.jour <= fin]
        a_rows = [n for n in nav_a if debut <= n.jour <= fin]
        if not fills or not d_rows or not a_rows:
            out.append(Tranche(nom, False, None, None, len(fills)))
            continue
        c_d = cagr(d_rows[0].nav, d_rows[-1].nav, debut, fin)
        c_a = cagr(a_rows[0].nav, a_rows[-1].nav, debut, fin)
        out.append(Tranche(nom, True, c_d, c_a, len(fills)))
    return out


def tranches_gagnees(tranches: list[Tranche]) -> int:
    return sum(
        1
        for t in tranches
        if t.compte and t.cagr_d is not None and t.cagr_a is not None and t.cagr_d >= t.cagr_a
    )


def code_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def sha256_fichier(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for bloc in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(bloc)
    return digest.hexdigest()


def ouvrir_run(zip_path: Path, lock_path: Path, expected_sha: str = EXPECTED_ZIP_SHA256) -> dict:
    """Écrit le verrou. Un second appel sur le même fichier est refusé.

    Ne charge pas les séries et ne calcule aucun backtest.
    """
    digest = sha256_fichier(zip_path)
    if digest != expected_sha:
        raise Casaliq5LockError("SHA-256 du ZIP différent : pas de run")
    if lock_path.exists():
        raise Casaliq5LockError("second lancement refusé")
    payload = {
        "zip_sha256": digest,
        "code_sha256": code_sha256(),
        "date": datetime.now(timezone.utc).date().isoformat(),
    }
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def execute_protocol(zip_path: Path, lock_path: Path) -> None:
    """Premier run uniquement, sur ordre explicite. Refus si le verrou existe."""
    ouvrir_run(zip_path, lock_path)
    raise Casaliq5LockError(
        "Verrou posé. Le parcours des 77 CSV n'est pas lancé dans ce processus : "
        "ordre de run séparé requis."
    )
