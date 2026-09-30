from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

Tendance = Literal["haussière", "baissière", "neutre"]
RsiZone = Literal["survente", "surachat", "neutre"]
StrategieBacktest = Literal["mm_cross", "rsi", "ibs", "rsi2", "roc", "donchian"]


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


StrategieScan = Literal["rsi2", "ibs", "roc", "donchian"]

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
