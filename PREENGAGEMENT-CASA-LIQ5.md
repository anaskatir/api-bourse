# Pré-engagement — Casa liquide, 5 séances

Document gelé **avant** tout code de stratégie, tout backtest, tout essai
papier et tout commit. Un seuil lu après un résultat ne se change pas. Si
une règle doit bouger, on ouvre une nouvelle variante nommée.

Les constantes **3 %**, **20 séances** et **5 séances** ne sont pas issues
d’un walk-forward. Elles viennent des **27 jours observés** de l’essai 1.0
(7 octobre → 6 novembre 2026, dernière cote réelle le 30 octobre) : titres
sans volume négociable (MOX, ZDJ, MLE), ticket trop gros face au marché,
lignes TGC / GTM / MLE non vendues faute de RSI > 60. C’est un échantillon
court. On le dit ici pour ne pas le relabeler « calibré 2012-2026 » après
coup.

**A a déjà été vu sur ces données.** Les seuils RSI(2) < 10 / > 60, le ZIP
Kaggle et la fenêtre 2012-03-26 → 2026-03-27 ont déjà servi au scanner, aux
backtests CRS / MIC / MDP / NKL, et à l’essai 1.0 (fill à la clôture du
signal, pas au T+1). A n’est pas une règle aveugle. Le T+1, le volume, le
filtre et la sortie 5 séances sont la partie non vue. On ne présente pas A
comme une découverte de ce run.

Fenêtre unique : **2012-03-26 → 2026-03-27**. Source titres et MASI : ZIP
Kaggle `cse-data/stock/*.csv` et `cse-data/index/MASI.csv`. Les barres
Wafabourse d’après le trou de 2026 sont hors test.

**ZIP.** Chemin d’enregistrement : `C:\Users\anask\Documents\gomycode2\archive.zip`.
Taille : 2 694 465 octets. SHA-256 :

    c9cc8888fec542a2aafc6d2a2458c88508ea7761f18b422c8f1aa4e02e0ef1be

Le run commence par recalculer ce hash. S’il diffère : pas de run. Le ZIP
est un instantané. Il **peut ne pas contenir les sociétés radiées avant
2026** qui n’étaient déjà plus dans l’export Kaggle. Les cinq tickers du
ZIP sans cote live aujourd’hui (AGM, NEJ, PRO, SRM, UMR) sont gardés. Les
radiations absentes du ZIP restent invisibles : biais du survivant
partiellement seulement.

Deux runs, mêmes variantes A/B/C/D, mêmes frais, même fenêtre :

- Par titre (100 % investi ou cash) = **diagnostic** (médianes, quantiles,
  univers apparié, bootstrap, épisodes par titre).
- Portefeuille (3 lignes, 35 %, 18 % cash, 1 achat/jour) = **décisionnel**.
  Seul ce run autorise un essai papier.

Sans le run portefeuille, un succès par titre **ne se transpose pas**. Ici
le portefeuille est obligatoire et c’est lui qui décide.

Chaque run enregistre un journal des trades (ticker, signal J, fill J+1,
prix, frais, quantité, raison) et une valeur quotidienne (NAV à la clôture,
cash, titres).

## Formules gelées (toutes)

années (fenêtre entière) =

    (date(2026, 3, 27) - date(2012, 3, 26)).days / 365.25

turnover_i =

    Volume_i × Close_i

    si Volume_i > 0 et Close_i > 0 ; sinon i n’entre pas dans la médiane.

    Volume_i = nombre de titres (ZIP). Close_i = clôture en MAD.
    Produit = MAD. Pas le champ live Wafa (déjà en MAD). Pas de VWAP :
    High/Low trop souvent égaux à Close.

mediane_20(J) =

    médiane des turnover_i des 20 séances à Volume > 0
    prises dans {J-1, J-2, …, J-40}

    J exclu. Moins de 20 valeurs dans ces 40 séances : pas d’entrée B/D.

CAGR_port(X) =

    (NAV_fin(X) / 8300) ** (1 / années) − 1

    NAV_fin = valeur du livre X à la clôture du 2026-03-27.
    Le cash de départ compte (fenêtre entière, pas depuis le premier trade).

CAGR_port(X, Sk) = (même courbe, découpée, pas un nouveau capital)

    (NAV_fin_k(X) / NAV_debut_k(X)) ** (1 / années_k) − 1

    NAV_debut_k = NAV à la première séance de Sk.
    NAV_fin_k = NAV à la dernière séance de Sk.
    années_k = (date_fin_Sk − date_debut_Sk).days / 365.25

CAGR_X(t) =

    (1 + P_X(t) / 100) ** (1 / années_t) − 1

    années_t = (date_fin_t − date_debut_t).days / 365.25
    P_X(t) = performance_strategie_pct de X sur t (fills T+1, frais du run).
    0 entrée → P = 0 → CAGR = 0.
    si 1 + P/100 ≤ 0 → CAGR_X(t) = −1.
    si années_t ≤ 0 → t sort de U.

CAGR_BH(t) = même formule, P = performance_buy_and_hold_pct de t
(frais 0,45 % au premier et au dernier cours de t).

CAGR_MASI =

    (Close_MASI(2026-03-27) / Close_MASI(2012-03-26)) ** (1 / années) − 1

    Source : ZIP `cse-data/index/MASI.csv` (3476 séances, 2012-03-26 Close
    10997.51 → 2026-03-27 Close 17221.05). Pas de frais 0,45 % sur l’indice.
    Cette série **couvre** la fenêtre → critère **bloquant** (§10).
    Limite connue : le MASI du ZIP est un **indice de prix**, sans
    dividendes. Il sous-estime le rendement total d’un portefeuille
    d’actions qui encaisserait les coupons. On le compare quand même, tel
    quel.

Marge D vs A (portefeuille, écrite avant le run) =

    CAGR_port(D) − CAGR_port(A) ≥ 0,5 point de pourcentage

    0,5 point = 0,005 en décimal. Un écart de 0,01 % ne passe pas.

## 1. Volume historique

ZIP : Volume renseigné à 100 % sur ~152 895 séances titres (145 zéros en
2013, 1 en 2014, 0 NULL). Formules : turnover_i et mediane_20(J) ci-dessus.

## 2. Ticket (B et D)

Capital de référence = 8 300 MAD. Ticket = 35 % × 8 300 = 2 905 MAD.

Entrée B/D seulement si 2 905 ≤ 3 % × mediane_20(J), soit mediane_20 ≥
96 833,33 MAD. Run par titre : le filtre autorise ou refuse. Run
portefeuille : la quantité est en plus plafonnée par le sizing §6.

## 3. Variantes

- A : entrée RSI(2) < 10 ; sortie RSI(2) > 60. Référence règles essai 1.0,
  pas le journal live (celui-là fillait à la clôture du signal).
- B : A + mediane_20 et ticket 3 %.
- C : A, plus sortie à la 5e séance en position.
- D : B + C.

C/D : le jour du fill d’entrée compte pour 1. Signal de sortie temps à la
clôture de la 5e barre déjà en position. Pas de sortie temps le jour du fill
d’entrée. Pas de SMA200, news, Fibonacci, ni stop en MAD.

**RSI(2).** Wilder, période 2, calculé uniquement sur la colonne Close du
ZIP, dans l’ordre des dates. Première valeur à la 3e clôture (2 variations).
Amorçage : avg_gain et avg_loss = moyenne des 2 premières variations
(gain/perte, index 1 et 2). Ensuite, pour chaque séance i :

    avg_gain_i = (avg_gain_{i-1} × 1 + gain_i) / 2
    avg_loss_i = (avg_loss_{i-1} × 1 + loss_i) / 2
    RS_i = avg_gain_i / avg_loss_i
    RSI_i = 100 − 100 / (1 + RS_i)

Si avg_loss_i = 0 : RSI = 100 si avg_gain_i > 0, sinon 50. Pas de signal
tant que le RSI est indéfini. Identique à `rsi_wilder(close, period=2)` du
moteur actuel.

**Choix de l’achat** s’il reste plusieurs signaux d’entrée le même J, après
filtres (cote, volume, liquidité B/D, pas déjà détenu, pas vendu ce J+1) :

1. RSI(2) le plus bas ;
2. en cas d’égalité, mediane_20(J) la plus élevée ;
3. en cas d’égalité encore, ticker en ordre alphabétique croissant.

Un seul achat par séance.

## 4. Signal, ordre, T+1, volume nul

RSI et règles à la clôture de J. Aucun fill à cette clôture, A/B/C/D, deux
runs.

- Prix : ouverture de J+1 si renseignée et > 0, sinon clôture de J+1.
- Pas de J+1 : signal caduc.
- Aucun signal si Volume(J) = 0 ou NULL.
- Aucun ordre si Volume(J+1) = 0 ou NULL.
- Entrée : Volume(J+1)=0 → achat annulé, pas de report.
- Sortie : Volume(J)=0 → pas de signal, on reste. Volume(J+1)=0 → vente
  reportée au premier jour suivant à volume > 0. Fin de série en position :
  clôture forcée au dernier jour à volume > 0 s’il existe, sinon à la
  dernière clôture.

## 5. Frais et sensibilité +0,20 %

Primaire : 0,45 % par côté sur le prix T+1. Pas de glissement d’écart en
plus (le 3 % est le proxy).

Sensibilité, décisionnelle pour le portefeuille : 0,65 % par côté. Exige
aussi CAGR_port(D) > 0 et la marge 0,5 point vs A. Sinon échec, même si le
0,45 % passait.

## 6. Run portefeuille (décisionnel)

Capital 8 300 MAD, isolé par variante. Chaque jour J, après clôture :

1. Signaux selon la variante, sous §4.
2. Ordres pour J+1 : ventes d’abord, puis au plus un achat.
3. Taille : min(cash − plancher 18 %, 35 % du capital initial, titres
   finançables au prix T+1). Max 3 lignes. Pas d’achat le jour d’un trim.
   Pas de rachat d’un titre vendu le même J+1.

**Trim** (conservé, aligné essai 1.0, exécuté au T+1). Après les sorties,
avant l’achat. Pour chaque ligne encore ouverte :

- Seuil : quantité × Close_J > 2 905 MAD (35 % du capital initial 8 300).
- Prix d’exécution : ouverture de J+1 si renseignée et > 0, sinon clôture
  de J+1. Même interdiction volume nul que les autres ventes (§4) : si
  Volume(J+1)=0, le trim est reporté.
- Cible : max(1, floor(2 905 / prix_exécution)) titres.
- Ordre : vente de (quantité − cible) si cette différence ≥ 1.

Un trim le jour J interdit l’achat prévu pour J+1. Le trim n’est pas un
stop de perte.

Marquage NAV : cash + quantité × clôture du jour. CAGR_port : formule
ci-dessus.

## 7. Stabilité — 4 sous-périodes, écrite avant le run

Même courbe de valeur portefeuille, quatre tranches d’environ 3,5 ans :

- S1 : 2012-03-26 → 2015-09-26
- S2 : 2015-09-27 → 2019-03-26
- S3 : 2019-03-27 → 2022-09-26
- S4 : 2022-09-27 → 2026-03-27

Sur chaque Sk : CAGR_port(X, Sk) selon la formule gelée. Une tranche
**compte** seulement si le livre D y a au moins un fill d’entrée. Sinon la
tranche est un **échec** (elle n’est pas « D ≥ A »). Réussite seulement si
CAGR_port(D, Sk) ≥ CAGR_port(A, Sk) pour **au moins 3 des 4** tranches, au
run 0,45 %. Pas de marge 0,5 point sur les tranches. On publie les quatre
écarts et, pour chacune, le nombre de fills D. À 0,65 % on publie les mêmes
tranches ; elles ne s’ajoutent pas aux exigences 0,65 % (celles-ci restent
CAGR_port(D) > 0 et marge 0,5 vs A).

## 8. Univers

77 CSV titres, y compris AGM, NEJ, PRO, SRM, UMR (404 live). Live le
8 novembre 2026 absents du ZIP : ABOAG (DA BOA 1/43 2026), T2S (T2S GROUP
HOLDING). Intersection 72. Hors test : ABOAG, T2S, Wafa après le 27/03/2026.

U = tickers parmi les 77 avec au moins 15 clôtures dans la fenêtre.
U_D = { t ∈ U | D a au moins 1 entrée sur t }.

On publie |U|, |U_D|, et pour A, B, C, D le nombre de titres de U à 0
entrée. Stats par titre **deux fois** : sur U et sur U_D.

## 9. Diagnostic par titre (ne décide pas)

CAGR_X(t) : formule gelée. Médiane(X, Ω) et quantile 10 %(X, Ω) sur
Ω ∈ {U, U_D} (quantile 0,10, interpolation linéaire,
pandas.Series.quantile(0.1, interpolation="linear")).

Médiane BH(Ω) = médiane des CAGR_BH(t) sur Ω, **pas** la moyenne. CAGR_MASI
se publie **à côté** de cette médiane BH.

Épisodes **par titre** (diagnostic) : entrées d’un même ticker fusionnées
si l’écart entre fill de sortie précédent et fill d’entrée suivant est
strictement < 5 séances. n_episodes_titre(X) = somme sur U. On publie. Ce
n’est pas le minimum de réussite.

Bootstrap titres : 1 000 tirages avec remise dans Ω, IC percentile 90 % de
médiane(CAGR_D) − médiane(CAGR_A), U et U_D. On publie la borne inf. Pas un
veto du papier.

## 10. Réussite de D — portefeuille seulement

Épisodes **de marché** (décision, portefeuille D) : ensemble des jours de
**fill d’entrée** (J+1) tous titres confondus. On trie ces jours de séance.
Deux jours d’entrée sont fusionnés dans le même épisode si l’écart en
séances de bourse est **strictement < 5**. n_episodes_marche(D) = nombre
d’épisodes après fusion. Minimum écrit : **n_episodes_marche(D) ≥ 25**.

À **0,45 %**, D va en papier seulement si **tout** est vrai :

1. CAGR_port(D) > 0
2. n_episodes_marche(D) ≥ 25
3. CAGR_port(D) ≥ médiane BH(U)
4. CAGR_port(D) ≥ CAGR_MASI   [bloquant : le ZIP MASI couvre la fenêtre]
5. CAGR_port(D) − CAGR_port(A) ≥ 0,5 point
6. CAGR_port(D, Sk) ≥ CAGR_port(A, Sk) sur au moins 3 des 4 sous-périodes §7

À **0,65 %** :

1. CAGR_port(D) > 0
2. CAGR_port(D) − CAGR_port(A) ≥ 0,5 point

Sinon échec.

Le diagnostic §9 se publie en entier. Il n’a pas de veto. S’il contredit le
portefeuille, on l’écrit ; on n’invente pas un critère après coup.

Échec : on n’assouplit ni le 3 %, ni les 20, ni les 5, ni 25 épisodes, ni
la marge 0,5, ni le 3/4, ni le MASI.

B (diagnostic, règle seule) abandonné si médiane(B, U) < médiane(A, U) et
quantile 10 %(B, U) ≤ quantile 10 %(A, U).

C (diagnostic, règle seule) abandonné si la durée moyenne des trades du run
par titre ne baisse pas d’au moins 20 % versus A, ou si médiane(C, U) <
médiane(A, U) − 0,5 point de CAGR.

## 11. Papier 30 jours — critères opérationnels seulement

Si D réussit le portefeuille, un essai 4.0 de 30 jours peut suivre. Ce mois
ne juge pas la stratégie. Pas de cible de P&L.

- Fill T+1 (ouverture si disponible, sinon clôture), jamais à la clôture du
  signal.
- Sizing 3 / 35 % du capital initial / 18 % cash / 1 achat par séance.
- Volume nul : pas de signal, pas d’ordre.
- Absent de la cote live : pas d’achat ; ligne ouverte annulée au coût.
- Pas de POST /essai/appliquer avant 16:05 Africa/Casablanca.
- Sortie RSI > 60 ou 5e séance (règles D).
- Arrêt anticipé si, 5 séances de bourse de suite, pas d’ouverture ni de
  clôture exploitables, ou API injoignable.

## 12. Ordre de travail

1. Valider **ce** fichier.
2. Le committer **avant** le premier run (pas avant ta validation).
3. Recalculer le SHA-256 du ZIP ; refuser si différent.
4. Coder les deux runs et A/B/C/D en T+1, sans modifier rsi2 live, essai 2.0,
   ni Connors.
5. Un seul couple de runs 2012-03-26 → 2026-03-27 (0,45 % puis 0,65 %).
6. Publier journaux, NAV quotidiennes, U / U_D, 4 sous-périodes, MASI à
   côté du BH, portefeuille. Stop.

Pas de second run « pour voir ».

**Fenêtre unique, pas de hors-échantillon.** Il n’y a pas de période de
test tenue de côté. Une réussite de D n’autorise **que** l’essai papier
30 jours du §11, capital fictif. Pas d’argent réel, pas d’ordre courtier,
pas d’élargissement de la fenêtre pour « confirmer ».
