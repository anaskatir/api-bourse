"""Portefeuille simulé : suivi de lots fictifs et comparaison factuelle au MASI.

Aucun ordre n'est transmis. Les chiffres décrivent un suivi rétrospectif,
ils ne constituent pas un conseil d'investissement.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from fastapi import HTTPException

from app.db import (
    PositionRow,
    as_casablanca,
    create_position,
    delete_position,
    dernier_cours,
    get_position,
    index_history_for,
    list_positions,
    ticker_historise,
    update_position,
)
from app.models import (
    AVERTISSEMENT_PORTEFEUILLE,
    PointIndice,
    PositionCreate,
    PositionPatch,
    PositionValorisee,
    PortefeuillePerformance,
)

# Un mois de séances : en deçà, l'écart portefeuille/MASI est calculable
# mais trop court pour être lu comme une tendance.
SEUIL_SEANCES_SIGNIFICATIF = 20


def _aujourdhui() -> date:
    return as_casablanca(datetime.now(timezone.utc)).date()


def _notes(value: str | None) -> str | None:
    if value is None:
        return None
    texte = value.strip()
    return texte or None


def _ticker_connu(ticker: str, tickers_cote: set[str]) -> bool:
    key = ticker.upper()
    return key in tickers_cote or ticker_historise(key)


def _cours(ticker: str, cours_live: dict[str, float]) -> float | None:
    key = ticker.upper()
    if key in cours_live:
        return cours_live[key]
    return dernier_cours(key)


def _arrondi_mad(value: float) -> float:
    return round(value, 2)


def _arrondi_pct(value: float) -> float:
    return round(value, 4)


def valoriser(row: PositionRow, cours_live: dict[str, float]) -> PositionValorisee:
    ouverte = row.date_vente is None
    cout = row.quantite * row.prix_achat
    cours = _cours(row.ticker, cours_live)
    if ouverte:
        prix_ref = cours
    else:
        prix_ref = row.prix_vente
    valeur = None if prix_ref is None else row.quantite * prix_ref
    pnl = None if valeur is None else valeur - cout
    pnl_pct = None if pnl is None or cout == 0 else (pnl / cout) * 100.0
    return PositionValorisee(
        id=row.id,
        ticker=row.ticker,
        quantite=row.quantite,
        prix_achat=row.prix_achat,
        date_achat=row.date_achat,
        date_vente=row.date_vente,
        prix_vente=row.prix_vente,
        notes=row.notes,
        statut="ouverte" if ouverte else "soldee",
        cours_actuel=cours,
        cout=_arrondi_mad(cout),
        valeur=None if valeur is None else _arrondi_mad(valeur),
        pnl_mad=None if pnl is None else _arrondi_mad(pnl),
        pnl_pct=None if pnl_pct is None else _arrondi_pct(pnl_pct),
    )


def _valider_dates(date_achat: date, date_vente: date | None) -> None:
    today = _aujourdhui()
    if date_achat > today:
        raise HTTPException(status_code=400, detail="La date d'achat ne peut pas être dans le futur.")
    if date_vente is None:
        return
    if date_vente > today:
        raise HTTPException(status_code=400, detail="La date de vente ne peut pas être dans le futur.")
    if date_vente < date_achat:
        raise HTTPException(status_code=400, detail="La date de vente est antérieure à la date d'achat.")


def _valider_solde(date_vente: date | None, prix_vente: float | None) -> None:
    if (date_vente is None) != (prix_vente is None):
        raise HTTPException(
            status_code=400,
            detail="Une position soldée exige à la fois date_vente et prix_vente.",
        )


def creer(body: PositionCreate, tickers_cote: set[str], cours_live: dict[str, float]) -> PositionValorisee:
    ticker = body.ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="Ticker vide.")
    if not _ticker_connu(ticker, tickers_cote):
        raise HTTPException(status_code=404, detail=f"Ticker {ticker} introuvable")
    _valider_dates(body.date_achat, None)
    row = create_position(
        ticker=ticker,
        quantite=body.quantite,
        prix_achat=body.prix_achat,
        date_achat=body.date_achat,
        notes=_notes(body.notes),
    )
    return valoriser(row, cours_live)


def lister(cours_live: dict[str, float]) -> list[PositionValorisee]:
    return [valoriser(row, cours_live) for row in list_positions()]


def modifier(
    position_id: int,
    body: PositionPatch,
    _tickers_cote: set[str],
    cours_live: dict[str, float],
) -> PositionValorisee:
    row = get_position(position_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Position {position_id} introuvable")

    payload = body.model_dump(exclude_unset=True)
    if "quantite" in payload and payload["quantite"] is not None:
        row.quantite = payload["quantite"]
    if "prix_achat" in payload and payload["prix_achat"] is not None:
        row.prix_achat = payload["prix_achat"]
    if "date_achat" in payload and payload["date_achat"] is not None:
        row.date_achat = payload["date_achat"]
    if "notes" in payload:
        row.notes = _notes(payload["notes"])

    if "date_vente" in payload:
        row.date_vente = payload["date_vente"]
    if "prix_vente" in payload:
        row.prix_vente = payload["prix_vente"]

    # Solder : date de vente sans prix → cours actuel (live, sinon dernière barre).
    if row.date_vente is not None and row.prix_vente is None:
        cours = _cours(row.ticker, cours_live)
        if cours is None:
            raise HTTPException(
                status_code=400,
                detail="Impossible de solder sans prix_vente : aucun cours n'est disponible pour ce ticker.",
            )
        row.prix_vente = cours

    _valider_dates(row.date_achat, row.date_vente)
    _valider_solde(row.date_vente, row.prix_vente)

    return valoriser(update_position(row), cours_live)


def supprimer(position_id: int) -> None:
    if not delete_position(position_id):
        raise HTTPException(status_code=404, detail=f"Position {position_id} introuvable")


def _point_masi_debut(points: list[PointIndice], cible: date) -> tuple[PointIndice | None, bool]:
    """Référence MASI au début de la période.

    Un point à la date cible ou avant : couverture complète.
    Sinon le premier point postérieur : comparaison possible mais partielle.
    """
    avant = [p for p in points if p.date <= cible]
    if avant:
        return avant[-1], True
    apres = [p for p in points if p.date > cible]
    if apres:
        return apres[0], False
    return None, False


def _fmt_pct(value: float) -> str:
    return f"{value:+.2f} %"


def _message_performance(
    *,
    vide: bool,
    pnl_pct: float | None,
    masi_pct: float | None,
    ecart_pct: float | None,
    comparaison_disponible: bool,
    comparaison_significative: bool,
    couverture_complete: bool,
    n_seances: int,
    periode_debut: date | None,
    masi_date_debut: date | None,
    cours_manquants: bool,
) -> str:
    if vide:
        return "Aucune position simulée."
    if cours_manquants or pnl_pct is None:
        return "Impossible de valoriser le portefeuille : cours manquant sur au moins une position ouverte."
    texte = f"Performance du portefeuille sur cette période : {_fmt_pct(pnl_pct)}."
    if not comparaison_disponible or masi_pct is None:
        return (
            f"{texte} Historique MASI insuffisant pour calculer la performance de l'indice "
            "sur la même période."
        )
    texte = (
        f"{texte} Celle du MASI : {_fmt_pct(masi_pct)}."
        + (f" Écart : {_fmt_pct(ecart_pct)}." if ecart_pct is not None else "")
    )
    if not couverture_complete and periode_debut and masi_date_debut:
        texte += (
            f" L'historique MASI local commence le {masi_date_debut.isoformat()} "
            f"(première position le {periode_debut.isoformat()}) : "
            "la comparaison ne couvre pas toute la période de détention."
        )
    if n_seances < SEUIL_SEANCES_SIGNIFICATIF:
        texte += (
            f" Période trop courte ({n_seances} séance{'s' if n_seances != 1 else ''}) "
            "pour interpréter cet écart comme une tendance."
        )
    return texte


def performance(
    cours_live: dict[str, float],
    masi_actuel: float | None,
    masi_actuel_date: date | None,
) -> PortefeuillePerformance:
    lignes = lister(cours_live)
    if not lignes:
        return PortefeuillePerformance(
            message=_message_performance(
                vide=True,
                pnl_pct=None,
                masi_pct=None,
                ecart_pct=None,
                comparaison_disponible=False,
                comparaison_significative=False,
                couverture_complete=False,
                n_seances=0,
                periode_debut=None,
                masi_date_debut=None,
                cours_manquants=False,
            ),
            avertissement=AVERTISSEMENT_PORTEFEUILLE,
        )

    ouvertes = [p for p in lignes if p.statut == "ouverte"]
    soldees = [p for p in lignes if p.statut == "soldee"]
    cours_manquants = any(p.valeur is None for p in ouvertes)

    cout_total = sum(p.cout for p in lignes)
    cout_ouvert = sum(p.cout for p in ouvertes)
    valeur_actuelle = sum(p.valeur or 0.0 for p in ouvertes if p.valeur is not None)

    if cours_manquants:
        pnl_mad = None
        pnl_pct = None
    else:
        pnl_mad = sum((p.pnl_mad or 0.0) for p in lignes)
        pnl_pct = None if cout_total == 0 else (pnl_mad / cout_total) * 100.0

    periode_debut = min(p.date_achat for p in lignes)
    periode_fin = _aujourdhui()

    points = index_history_for("MASI")
    ref_debut, couverture = _point_masi_debut(points, periode_debut)

    masi_fin = masi_actuel
    masi_date_fin = masi_actuel_date
    if masi_fin is None and points:
        dernier = points[-1]
        masi_fin = dernier.valeur
        masi_date_fin = dernier.date

    masi_debut = ref_debut.valeur if ref_debut else None
    masi_date_debut = ref_debut.date if ref_debut else None
    n_seances = 0
    if masi_date_debut and masi_date_fin:
        n_seances = len([p for p in points if masi_date_debut <= p.date <= masi_date_fin])
        if masi_actuel is not None and (not points or points[-1].date < masi_date_fin):
            n_seances += 1

    masi_pct = None
    if masi_debut and masi_fin and masi_debut != 0:
        masi_pct = ((masi_fin - masi_debut) / masi_debut) * 100.0

    comparaison_disponible = masi_pct is not None and pnl_pct is not None
    comparaison_significative = (
        comparaison_disponible and n_seances >= SEUIL_SEANCES_SIGNIFICATIF and couverture
    )
    ecart_pct = None
    if comparaison_disponible and masi_pct is not None and pnl_pct is not None:
        ecart_pct = pnl_pct - masi_pct

    pnl_pct_arr = None if pnl_pct is None else _arrondi_pct(pnl_pct)
    masi_pct_arr = None if masi_pct is None else _arrondi_pct(masi_pct)
    ecart_arr = None if ecart_pct is None else _arrondi_pct(ecart_pct)

    return PortefeuillePerformance(
        n_ouvertes=len(ouvertes),
        n_soldees=len(soldees),
        valeur_actuelle=_arrondi_mad(valeur_actuelle),
        cout_ouvert=_arrondi_mad(cout_ouvert),
        cout_total=_arrondi_mad(sum(p.cout for p in lignes)),
        pnl_mad=None if pnl_mad is None else _arrondi_mad(pnl_mad),
        pnl_pct=pnl_pct_arr,
        periode_debut=periode_debut,
        periode_fin=periode_fin,
        performance_portefeuille_pct=pnl_pct_arr,
        performance_masi_pct=masi_pct_arr,
        masi_debut=None if masi_debut is None else round(masi_debut, 4),
        masi_fin=None if masi_fin is None else round(masi_fin, 4),
        masi_date_debut=masi_date_debut,
        masi_date_fin=masi_date_fin,
        n_seances_masi=n_seances,
        ecart_pct=ecart_arr,
        comparaison_disponible=comparaison_disponible,
        comparaison_significative=comparaison_significative,
        positions=lignes,
        message=_message_performance(
            vide=False,
            pnl_pct=pnl_pct_arr,
            masi_pct=masi_pct_arr,
            ecart_pct=ecart_arr,
            comparaison_disponible=comparaison_disponible,
            comparaison_significative=comparaison_significative,
            couverture_complete=couverture,
            n_seances=n_seances,
            periode_debut=periode_debut,
            masi_date_debut=masi_date_debut,
            cours_manquants=cours_manquants,
        ),
        avertissement=AVERTISSEMENT_PORTEFEUILLE,
    )
