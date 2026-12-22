from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

Tendance = Literal["haussière", "baissière", "neutre"]
RsiZone = Literal["survente", "surachat", "neutre"]
StrategieBacktest = Literal[
    "mm_cross", "rsi", "ibs", "rsi2", "rsi2_sma200", "connors_pullback", "roc", "donchian"
]


class Action(BaseModel):
    ticker: str
    nom: str
    isin: Optional[str] = None
    secteur: Optional[str] = None
    statut: Optional[str] = None
    dernier_cours: float
    variation_pct: float
    variation_abs: Optional[float] = None
    ouverture: Optional[float] = None
    plus_haut: Optional[float] = None
    plus_bas: Optional[float] = None
    cours_reference: Optional[float] = None
    volume: Optional[float] = None
    quantite: Optional[float] = None
    capitalisation: Optional[float] = None
    horodatage: Optional[str] = None
    source: str


class Indice(BaseModel):
    code: str
    nom: str
    valeur: float
    variation_pct: float
    variation_abs: Optional[float] = None
    plus_haut: Optional[float] = None
    plus_bas: Optional[float] = None
    cours_veille: Optional[float] = None
    source: str


class PointHistorique(BaseModel):
    """Barre quotidienne (une ligne par ticker et par séance)."""

    ticker: str
    date: date
    cours_cloture: float
    cours_courant: float
    variation: float
    ouverture: Optional[float] = None
    plus_haut: Optional[float] = None
    plus_bas: Optional[float] = None
    volume: Optional[float] = None
    capitalisation: Optional[float] = None
    source: str


class PointIndice(BaseModel):
    code: str
    date: date
    valeur: float
    variation: float
    source: str


class SnapshotMarche(BaseModel):
    scraped_at: datetime
    source: str
    delay_minutes: int = 15
    actions: list[Action] = Field(default_factory=list)
    masi: Optional[Indice] = None
    madex: Optional[Indice] = None


class HistoryCoverage(BaseModel):
    n_seances: int = 0
    date_debut: Optional[date] = None
    date_fin: Optional[date] = None
    n_tickers: int = 0
    n_indices: int = 0


class HealthResponse(BaseModel):
    status: str
    last_scrape_at: Optional[datetime] = None
    source: Optional[str] = None
    actions_count: int = 0
    cache_ttl_seconds: int
    delay_minutes: int = 15
    historique: HistoryCoverage = Field(default_factory=HistoryCoverage)


class IndicateursResponse(BaseModel):
    ticker: str
    seance: Optional[date] = None
    n_seances: int
    mm20: Optional[float] = None
    mm50: Optional[float] = None
    rsi: Optional[float] = None
    volume_relatif: Optional[float] = None
    message: Optional[str] = None


class AnalyseResponse(BaseModel):
    ticker: str
    cours_actuel: Optional[float] = None
    tendance: Optional[Tendance] = None
    rsi: Optional[float] = None
    rsi_zone: Optional[RsiZone] = None
    volume_relatif: Optional[float] = None
    backtest_disponible: bool
    message: Optional[str] = None


class BacktestResponse(BaseModel):
    ticker: str
    strategie: StrategieBacktest
    disponible: bool
    n_seances: int = 0
    periode_debut: Optional[date] = None
    periode_fin: Optional[date] = None
    n_signaux: Optional[int] = None
    n_entrees: Optional[int] = None
    n_sorties: Optional[int] = None
    performance_strategie_pct: Optional[float] = None
    performance_buy_and_hold_pct: Optional[float] = None
    win_rate_pct: Optional[float] = None
    duree_moyenne_seances: Optional[float] = None
    frais_par_transaction_pct: float = 0.45
    message: Optional[str] = None
    avertissement: str = (
        "Résultats rétrospectifs calculés sur l'historique local. "
        "Ils ne préjugent pas des performances futures et ne constituent pas un conseil d'investissement."
    )


StrategieScan = Literal["rsi2", "ibs", "rsi2_sma200", "connors_pullback", "roc", "donchian"]

AVERTISSEMENT_SCAN_MULTIPLE = (
    "Tester de nombreuses actions fait apparaître certains résultats extrêmes "
    "par simple hasard statistique. Un bon résultat ici ne garantit pas une "
    "performance future, d'autant plus qu'il repose sur peu de trades."
)


class BacktestScanItem(BaseModel):
    """Une ligne du scanner (même métriques que le backtest unitaire + métadonnées UI)."""

    ticker: str
    nom: str
    strategie: StrategieScan
    disponible: bool
    n_seances: int = 0
    periode_debut: Optional[date] = None
    periode_fin: Optional[date] = None
    n_signaux: Optional[int] = None
    n_entrees: Optional[int] = None
    n_sorties: Optional[int] = None
    performance_strategie_pct: Optional[float] = None
    performance_buy_and_hold_pct: Optional[float] = None
    ecart_pct: Optional[float] = None
    win_rate_pct: Optional[float] = None
    duree_moyenne_seances: Optional[float] = None
    frais_par_transaction_pct: float = 0.45
    message: Optional[str] = None
    peu_significatif: bool = False


class BacktestScanResponse(BaseModel):
    strategie: StrategieScan
    frais_par_transaction_pct: float
    n_tickers: int
    n_disponibles: int
    n_indisponibles: int
    duree_ms: int
    depuis_cache: bool = False
    avertissement_global: str = AVERTISSEMENT_SCAN_MULTIPLE
    avertissement: str = (
        "Résultats rétrospectifs calculés sur l'historique local. "
        "Ils ne préjugent pas des performances futures et ne constituent pas un conseil d'investissement."
    )
    resultats: list[BacktestScanItem] = Field(default_factory=list)


StatutPosition = Literal["ouverte", "soldee"]

AVERTISSEMENT_PORTEFEUILLE = (
    "Portefeuille simulé à des fins de test. "
    "Les performances passées ne préjugent pas des performances futures. "
    "Ceci n'est pas un conseil en investissement."
)

AVERTISSEMENT_SIGNAUX = (
    "Signaux calculés sur l'historique local (dernière séance). "
    "Usage éducatif / paper trading — pas un conseil d'investissement, "
    "aucun ordre n'est transmis à un courtier."
)

SignalSens = Literal["entree", "sortie"]


class SignalJourItem(BaseModel):
    ticker: str
    nom: str
    sens: SignalSens
    rsi2: float
    cours: float
    n_seances: int
    seance: date


class SignauxJourResponse(BaseModel):
    strategie: Literal["rsi2"] = "rsi2"
    seance: Optional[date] = None
    entry: float
    exit: float
    n_entrees: int = 0
    n_sorties: int = 0
    entrees: list[SignalJourItem] = Field(default_factory=list)
    sorties: list[SignalJourItem] = Field(default_factory=list)
    avertissement: str = AVERTISSEMENT_SIGNAUX


class EssaiDemarrerBody(BaseModel):
    capital: float = Field(15000, ge=500, le=10_000_000)
    duree_jours: int = Field(90, ge=14, le=365)
    strategie: Literal["swing_masi"] = "swing_masi"
    socle_monetaire_pct: float = Field(60.0, ge=0.0, le=80.0)
    risk_pct_par_trade: float = Field(1.5, ge=0.5, le=3.0)


class EssaiPositionOut(BaseModel):
    ticker: str
    nom: str = ""
    quantity: float
    avg_price: float
    cost_total: float = 0.0
    peak_price: float = 0.0
    stop_price: float = 0.0
    entry_date: Optional[str] = None
    bars_held: int = 0
    cours_actuel: Optional[float] = None
    valeur_actuelle: float = 0.0
    pnl_latent_mad: float = 0.0
    pnl_latent_pct: float = 0.0


class EssaiOrdrePendingOut(BaseModel):
    id: int
    signal_jour: str
    side: Literal["buy", "sell"]
    ticker: str
    signal_close: float
    roc60_pct: Optional[float] = None
    adv20_mad: Optional[float] = None
    atr20: Optional[float] = None
    raison: str


class EssaiNavPointOut(BaseModel):
    jour: str
    nav: float
    cash: float
    valeur_titres: float
    interets_cumules: float = 0.0
    frais_cumules: float = 0.0
    masi: Optional[float] = None
    masi_mm50: Optional[float] = None
    regime_haussier: bool = False
    nb_positions: Optional[int] = None
    nav_base100: float = 100.0
    masi_base100: Optional[float] = None


class EssaiCandidatLiveOut(BaseModel):
    ticker: str
    nom: str
    cours: float
    mm20: Optional[float] = None
    mm50: Optional[float] = None
    mm100: Optional[float] = None
    roc60_pct: Optional[float] = None
    rsi14: Optional[float] = None
    atr20_pct: Optional[float] = None
    vol5_ratio: Optional[float] = None
    flash_score: Optional[float] = None
    qualite_ammc: Literal["ok", "exclu"] = "ok"
    adv20_mad: float
    seances_actives_20: int
    eligible_tendance: bool
    motif: str


class EssaiRegimeLiveOut(BaseModel):
    seance: Optional[str] = None
    masi: Optional[float] = None
    masi_mm50: Optional[float] = None
    ecart_mm50_pct: Optional[float] = None
    regime_haussier: bool = False
    nb_liquides: int = 0
    nb_signaux_entree: int = 0
    candidats: list[EssaiCandidatLiveOut] = Field(default_factory=list)


class EssaiEvenementOut(BaseModel):
    id: int
    at: str
    jour: str
    kind: Literal["buy", "sell", "attente"]
    ticker: Optional[str] = None
    quantity: Optional[float] = None
    price: Optional[float] = None
    fees: Optional[float] = None
    cash_after: Optional[float] = None
    raison: str


class EssaiRunOut(BaseModel):
    id: int
    startedAt: str
    endsAt: str
    capitalInitial: float
    cash: float
    socleMonetairePct: float = 60.0
    cashSocle: float = 0.0
    riskPctParTrade: float = 1.5
    dividendesCumules: float = 0.0
    strategie: str
    status: str
    dernierJourApplique: Optional[str] = None
    fraisPct: float = 0.60
    tauxCashNetAnnuel: float = 1.84
    interetsCumules: float = 0.0
    fraisCumules: float = 0.0
    nTradesClotures: int = 0
    nTradesGagnants: int = 0
    winRatePct: Optional[float] = None
    maxDrawdownPct: float = 0.0
    navActuelle: float = 0.0
    pnlMad: float = 0.0
    performancePct: float = 0.0
    masiPerformancePct: Optional[float] = None
    alphaPct: Optional[float] = None


class EssaiEtatResponse(BaseModel):
    actif: bool
    run: Optional[EssaiRunOut] = None
    positions: list[EssaiPositionOut] = Field(default_factory=list)
    ordres_pending: list[EssaiOrdrePendingOut] = Field(default_factory=list)
    nav_historique: list[EssaiNavPointOut] = Field(default_factory=list)
    evenements: list[EssaiEvenementOut] = Field(default_factory=list)
    regime_live: Optional[EssaiRegimeLiveOut] = None
    avertissement: str = (
        "Essai paper trading Swing Liquide MASI. Aucun ordre n'est transmis à un courtier. "
        "Ceci n'est pas un conseil en investissement."
    )


class PositionCreate(BaseModel):
    ticker: str
    quantite: float = Field(..., gt=0)
    prix_achat: float = Field(..., gt=0)
    date_achat: date
    notes: Optional[str] = Field(None, max_length=512)


class PositionPatch(BaseModel):
    quantite: Optional[float] = Field(None, gt=0)
    prix_achat: Optional[float] = Field(None, gt=0)
    date_achat: Optional[date] = None
    date_vente: Optional[date] = None
    prix_vente: Optional[float] = Field(None, gt=0)
    notes: Optional[str] = Field(None, max_length=512)


class PositionValorisee(BaseModel):
    id: int
    ticker: str
    quantite: float
    prix_achat: float
    date_achat: date
    date_vente: Optional[date] = None
    prix_vente: Optional[float] = None
    notes: Optional[str] = None
    statut: StatutPosition
    cours_actuel: Optional[float] = None
    cout: float
    valeur: Optional[float] = None
    pnl_mad: Optional[float] = None
    pnl_pct: Optional[float] = None


class PortefeuillePerformance(BaseModel):
    n_ouvertes: int = 0
    n_soldees: int = 0
    valeur_actuelle: float = 0.0
    cout_ouvert: float = 0.0
    cout_total: float = 0.0
    pnl_mad: Optional[float] = None
    pnl_pct: Optional[float] = None
    periode_debut: Optional[date] = None
    periode_fin: Optional[date] = None
    performance_portefeuille_pct: Optional[float] = None
    performance_masi_pct: Optional[float] = None
    masi_debut: Optional[float] = None
    masi_fin: Optional[float] = None
    masi_date_debut: Optional[date] = None
    masi_date_fin: Optional[date] = None
    n_seances_masi: int = 0
    ecart_pct: Optional[float] = None
    comparaison_disponible: bool = False
    comparaison_significative: bool = False
    positions: list[PositionValorisee] = Field(default_factory=list)
    message: Optional[str] = None
    avertissement: str = AVERTISSEMENT_PORTEFEUILLE


class OpcvmItem(BaseModel):
    isin: str
    code_maroclear: Optional[str] = None
    nom: str
    societe_gestion: str
    nature: Optional[str] = None
    classification: str
    benchmark: Optional[str] = None
    periodicite: Optional[str] = None
    souscripteurs: Optional[str] = None
    affectation: Optional[str] = None
    grand_public: bool = False
    frais_souscription_pct: Optional[float] = None
    frais_rachat_pct: Optional[float] = None
    frais_gestion_pct: Optional[float] = None
    actif_net: Optional[float] = None
    vl: Optional[float] = None
    perf_ytd: Optional[float] = None
    perf_1s: Optional[float] = None
    perf_1m: Optional[float] = None
    perf_3m: Optional[float] = None
    perf_6m: Optional[float] = None
    perf_1a: Optional[float] = None
    perf_2a: Optional[float] = None
    perf_3a: Optional[float] = None
    perf_5a: Optional[float] = None


class OpcvmCategorieResume(BaseModel):
    classification: str
    nb_fonds: int
    actif_net_total: float
    ytd_moyen: Optional[float] = None
    perf_1a_moyenne: Optional[float] = None
    meilleur_nom: Optional[str] = None
    meilleur_ytd: Optional[float] = None


class OpcvmResponse(BaseModel):
    date_tableau: str
    titre: str
    source: str = "ASFIM"
    updated_at: str
    nb_fonds: int
    actif_net_total: float
    categories: list[OpcvmCategorieResume] = Field(default_factory=list)
    societes_gestion: list[str] = Field(default_factory=list)
    fonds: list[OpcvmItem] = Field(default_factory=list)
    avertissement: str = (
        "Données hebdomadaires publiques issues du tableau officiel ASFIM. "
        "Les performances passées ne préjugent pas des performances futures."
    )


class SurvivanteSemaine(BaseModel):
    ticker: str
    nom: str
    cours: float
    perf_semaine_pct: float
    variation_jour_pct: Optional[float] = None
    volume: Optional[float] = None


class SurvivantesSemaineResponse(BaseModel):
    date_debut: Optional[str] = None
    date_fin: Optional[str] = None
    nb_seances: int = 0
    nb_survivantes: int = 0
    survivantes: list[SurvivanteSemaine] = Field(default_factory=list)
