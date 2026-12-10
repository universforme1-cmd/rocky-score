#!/usr/bin/env python3
"""
Système v2 — crible d'une action selon les critères de Rocco adoptés le
10 déc. 2026 (porte unique). Remplace, pour les nouvelles analyses, le filtre
7 checks, la poche compounders et l'amendement « rendement exceptionnel ».

Usage :
    python3 systeme-v2.py INTU
    python3 systeme-v2.py --json data-v2.json INTU EXPE "Mueller Industries"

Checks (dans l'ordre d'exécution) :
  1. Intouchables (bloquants) : FCF TTM > 0 ; dette nette / EBITDA <= 2x
     (financières : non applicable) ; capitalisation >= 2 Md$ ; dilution
     < 5 %/an ; pas de cyclique au pic (secteur cyclique ET marge
     d'exploitation TTM >= 90 % du maximum disponible).
     Binaire et opacité : jugement manuel, affichés « à juger ».
  2. Qualité : ROIC moyen >= 15 % (financières : ROE moyen >= 15 %).
  3. Croissance retenue g = min(BPA historique, BPA consensus), plafonnée
     à 25 %/an ; barre g >= +7 %/an.
  4. Ancre prix : décote >= 25 % du sommet historique OU prix >= 20 % sous
     le DCF prudent figé (financières : décote seule).
  5. Rendement espéré = g + dividende + rachats nets - contraction du
     multiple >= 12 %/an. P/E de sortie = min(P/E forward, médiane
     historique, 25x) ; contraction = (sortie / actuel)^(1/5) - 1.

DCF prudent figé v2 : base FCF TTM ; croissance = min(revenus forward,
BPA forward, FCF, BPA historique), plafonnée à 25 % ; actualisation 10 % ;
terminale 3 % ; horizon 5 ans.

Verdict :
  NON        = un check structurel échoue (intouchable, qualité, croissance),
               ou le rendement échoue même sans contraction du multiple.
  PAS ENCORE = structure solide, seul le prix bloque (ancre ou rendement) :
               la fiche donne le prix maximum qui ferait passer.
  PASSE      = tous les checks passent. Reste à écrire la zone de prix et
               l'invalidation avec l'équipe avant tout achat.
  À VÉRIFIER = aucun échec, mais au moins une donnée manque (NON VÉRIFIÉ).

Limites honnêtes de la source (Yahoo Finance, gratuit) : 4 à 5 exercices
d'historique seulement (pas 5 ou 10 ans pleins) et 2 années de consensus
(pas 3). Chaque fiche affiche l'horizon réellement utilisé.
"""

import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone

import yfinance as yf

# Réutilise les briques éprouvées de rocky-score.py (récupération Yahoo,
# DCF, résolution des noms de compagnies, liste de tickers).
_ICI = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("rocky", os.path.join(_ICI, "rocky-score.py"))
rocky = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rocky)

BARRE_FCF = 0.0
BARRE_LEVIER = 2.0
BARRE_CAP = 2e9
BARRE_DILUTION = 0.05
BARRE_PIC = 0.90
BARRE_ROIC = 0.15
BARRE_G = 0.07
PLAFOND_G = 0.25
BARRE_DECOTE = 0.25
BARRE_SOUS_DCF = 0.20
BARRE_RENDEMENT = 0.12
PLAFOND_PE_SORTIE = 25.0
HORIZON = 5
SEUIL_MARGE_FCF_DCF = 0.02

SECTEURS_CYCLIQUES = {"Basic Materials", "Energy"}
MOTS_CYCLIQUES = (
    "semiconductor", "computer hardware", "building", "construction",
    "trucking", "railroad", "marine shipping", "airline", "auto",
    "steel", "copper", "aluminum", "chemical", "oil", "gas", "homebuild",
    "residential", "heavy", "freight", "metal fabrication", "lumber",
    "mining", "coal", "paper", "packaging",
)


def _num(x):
    return rocky._num(x)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def est_financiere(d):
    s = (d.get("sector") or "").lower()
    i = (d.get("industry") or "").lower()
    return "financial" in s or any(m in i for m in ("insurance", "bank", "capital markets", "asset management"))


def est_cyclique(d):
    if (d.get("sector") or "") in SECTEURS_CYCLIQUES:
        return True
    i = (d.get("industry") or "").lower()
    return any(m in i for m in MOTS_CYCLIQUES)


def cagr(debut, fin, annees):
    """Croissance annuelle composée ; None si non significative."""
    if debut is None or fin is None or annees <= 0 or debut <= 0 or fin <= 0:
        return None
    return (fin / debut) ** (1.0 / annees) - 1


def _ligne_annuelle(df, noms):
    """Série annuelle {date: valeur} triée de la plus ancienne à la plus récente."""
    if df is None or getattr(df, "empty", True):
        return []
    for n in noms:
        if n in df.index:
            out = []
            for k, v in df.loc[n].items():
                fv = _num(v)
                if fv is not None:
                    out.append((str(k)[:10], fv))
            out.sort()
            if out:
                return out
    return []


def complements_v2(ticker, d):
    """Données propres à la v2, en plus de rocky.fetch()."""
    tk = yf.Ticker(ticker)
    info = d.get("info") or {}
    x = {}
    try:
        fin = tk.income_stmt
    except Exception:  # noqa: BLE001
        fin = None
    try:
        bs = tk.balance_sheet
    except Exception:  # noqa: BLE001
        bs = None
    x["eps_hist"] = _ligne_annuelle(fin, ("Diluted EPS", "DilutedEPS", "Basic EPS", "BasicEPS"))
    x["eps_src"] = "BPA dilué publié"
    ni_c = _ligne_annuelle(fin, ("Net Income Common Stockholders", "NetIncomeCommonStockholders",
                                 "Diluted NI Availto Com Stockholders", "Net Income", "NetIncome"))
    sh_d = _ligne_annuelle(fin, ("Diluted Average Shares", "DilutedAverageShares",
                                 "Basic Average Shares", "BasicAverageShares"))
    sh_b = _ligne_annuelle(bs, ("Ordinary Shares Number", "OrdinarySharesNumber", "Share Issued", "ShareIssued"))
    x["shares_hist"] = sh_d
    # Yahoo ne publie plus toujours le BPA ni les actions moyennes dans le compte
    # de résultat (constaté le 10 déc. 2026 sur EME) : on reconstruit le BPA avec
    # les actions moyennes, sinon avec les actions au bilan de fin d'exercice.
    for sh_src, nom in ((sh_d, "bénéfice net / actions diluées moyennes"),
                        (sh_b, "bénéfice net / actions au bilan (fin d'exercice)")):
        if len(x["eps_hist"]) >= 3 or not ni_c or not sh_src:
            continue
        sh = dict(sh_src)
        calc = [(dt, ni / sh[dt]) for dt, ni in ni_c if sh.get(dt)]
        if len(calc) > len(x["eps_hist"]):
            x["eps_hist"] = calc
            x["eps_src"] = nom
    if len(x["eps_hist"]) < 3:
        try:
            x["diag_lignes"] = [str(i) for i in list(fin.index)[:80]] if fin is not None else []
        except Exception:  # noqa: BLE001
            x["diag_lignes"] = []
    # Dilution v2 : actions diluées moyennes (compte de résultat), repli bilan
    x["dilution"] = None
    x["dilution_src"] = None
    if len(sh_d) >= 2:
        x["dilution"] = cagr(sh_d[0][1], sh_d[-1][1], len(sh_d) - 1)
        x["dilution_src"] = f"actions diluées moyennes {sh_d[0][0][:4]}→{sh_d[-1][0][:4]}"
    if x["dilution"] is None:
        so = sh_b
        if len(so) >= 2:
            x["dilution"] = cagr(so[0][1], so[-1][1], len(so) - 1)
            x["dilution_src"] = f"actions au bilan {so[0][0][:4]}→{so[-1][0][:4]}"
    # Dividende : montant annuel / prix (le champ dividendYield de Yahoo a changé d'unité)
    price = _num(d.get("price"))
    dr = _num(info.get("dividendRate"))
    tay = _num(info.get("trailingAnnualDividendYield"))
    if dr is not None and price:
        x["div_yield"], x["div_src"] = dr / price, "dividende annuel / prix"
    elif tay is not None and tay < 0.25:
        x["div_yield"], x["div_src"] = tay, "rendement sur 12 mois (Yahoo)"
    else:
        x["div_yield"], x["div_src"] = 0.0, "aucun dividende trouvé"
    x["op_inc"] = _ligne_annuelle(fin, ("Operating Income", "EBIT"))
    x["revenue_hist"] = _ligne_annuelle(fin, ("Total Revenue", "Operating Revenue"))
    x["net_inc"] = _ligne_annuelle(fin, ("Net Income", "Net Income Common Stockholders"))
    x["equity"] = _ligne_annuelle(bs, ("Stockholders Equity", "Common Stock Equity"))
    x["op_margin_ttm"] = _num(info.get("operatingMargins"))
    x["trailing_eps"] = _num(info.get("trailingEps"))
    x["fwd_eps"] = None
    try:
        est = tk.earnings_estimate
        if est is not None and not est.empty and "+1y" in est.index:
            x["fwd_eps"] = _num(est.loc["+1y"].get("avg"))
    except Exception:  # noqa: BLE001
        pass
    # Sommet historique (clôtures mensuelles depuis l'introduction en bourse)
    x["ath"] = None
    x["closes"] = []
    try:
        h = tk.history(period="max", interval="1mo")["Close"]
        if h is not None and len(h) > 0:
            x["ath"] = float(h.max())
            x["closes"] = [(str(k)[:10], float(v)) for k, v in h.items() if v == v]
    except Exception:  # noqa: BLE001
        pass
    if d.get("high52"):
        x["ath"] = max(x["ath"] or 0.0, float(d["high52"])) or None
    return x


def mediane(vals):
    v = sorted(vals)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def pe_historiques(eps_hist, closes):
    """P/E de fin d'exercice : clôture mensuelle la plus proche / BPA dilué."""
    out = []
    if not closes:
        return out
    for dt, eps in eps_hist:
        if eps is None or eps <= 0:
            continue
        avant = [c for c in closes if c[0] <= dt]
        if not avant:
            continue
        out.append(avant[-1][1] / eps)
    return out


def dcf_detail(fcf, g, net_debt, shares, r=0.10, tg=0.03, n=HORIZON):
    """Valeur par action et part de la valeur terminale."""
    pv, f = 0.0, fcf
    for t in range(1, n + 1):
        f *= (1 + g)
        pv += f / (1 + r) ** t
    vt = f * (1 + tg) / (r - tg) / (1 + r) ** n
    total = pv + vt
    if not shares:
        return None, None
    return (total - (net_debt or 0)) / shares, (vt / total if total else None)


def calcule(d, x):
    """Applique le système v2. Renvoie le dict de fiche (sans date)."""
    fin_co = est_financiere(d)
    price = _num(d.get("price"))
    checks, flags, manquants = [], [], []

    def check(groupe, label, ok, val, barre, note="", pourquoi=""):
        checks.append({"groupe": groupe, "label": label, "ok": ok, "val": val,
                       "barre": barre, "note": note, "pourquoi": pourquoi})
        if ok is None:
            manquants.append(label)

    pct = lambda v, dec=1: "n/d" if v is None else f"{v * 100:+.{dec}f} %"  # noqa: E731
    pct0 = lambda v, dec=1: "n/d" if v is None else f"{v * 100:.{dec}f} %"  # noqa: E731

    # ---------- 1. Intouchables ----------
    fcf = _num(d.get("fcf"))
    check("Intouchables", "FCF TTM > 0", None if fcf is None else fcf > BARRE_FCF,
          rocky.fmt_money(fcf, d.get("currency", "")) if fcf is not None else "n/d", "> 0",
          d.get("fcf_source", ""), "Une entreprise qui brûle du cash dépend des marchés pour survivre.")

    debt, cash, ebitda = _num(d.get("debt")), _num(d.get("cash")), _num(d.get("ebitda"))
    net_debt = (debt or 0) - (cash or 0) if (debt is not None or cash is not None) else None
    if fin_co:
        check("Intouchables", "Dette nette / EBITDA ≤ 2×", True, "non applicable", "≤ 2×",
              "Financière : le levier se juge sur le bilan (à juger par l'équipe).",
              "Pour une banque ou un assureur, la dette fait partie du métier.")
        flags.append("Financière : solidité du bilan à juger manuellement.")
    else:
        lev = None
        if net_debt is not None and ebitda:
            lev = net_debt / ebitda if ebitda > 0 else None
        ok = None
        if net_debt is not None and net_debt <= 0:
            ok, lev_txt = True, "trésorerie nette"
        elif lev is not None:
            ok, lev_txt = lev <= BARRE_LEVIER, f"{lev:.2f}×"
        else:
            lev_txt = "n/d"
            if ebitda is not None and ebitda <= 0:
                ok, lev_txt = False, "EBITDA négatif"
        check("Intouchables", "Dette nette / EBITDA ≤ 2×", ok, lev_txt, "≤ 2×", "",
              "Une dette lourde transforme un mauvais trimestre en crise.")

    cap = _num(d.get("cap"))
    check("Intouchables", "Capitalisation ≥ 2 Md$", None if cap is None else cap >= BARRE_CAP,
          rocky.fmt_money(cap, d.get("currency", "")) if cap is not None else "n/d", "≥ 2 Md$", "",
          "Sous cette taille, liquidité et information sont moins fiables.")

    dil = x.get("dilution") if "dilution" in x else _num(d.get("dilution"))
    check("Intouchables", "Dilution < 5 %/an", None if dil is None else dil < BARRE_DILUTION,
          pct(dil), "< +5 %/an", (x.get("dilution_src") or "source n/d") + " (Yahoo). Émissions annoncées : à vérifier.",
          "Chaque action émise réduit ta part du gâteau.")

    # Cyclique au pic
    cyc = est_cyclique(d)
    marges = []
    rev = dict(x.get("revenue_hist") or [])
    for dt, oi in x.get("op_inc") or []:
        if rev.get(dt):
            marges.append(oi / rev[dt])
    m_ttm = x.get("op_margin_ttm")
    if not cyc:
        check("Intouchables", "Pas de cyclique au pic", True, "secteur non cyclique",
              "cyclique ET marge ≥ 90 % du max", f"Classement automatique ({d.get('industry') or 'n/d'}) : à confirmer.",
              "Un cyclique paraît le moins cher quand ses bénéfices sont au sommet.")
    elif m_ttm is None or not marges:
        check("Intouchables", "Pas de cyclique au pic", None, "marges n/d",
              "cyclique ET marge ≥ 90 % du max", "Secteur cyclique : marges historiques indisponibles.",
              "Un cyclique paraît le moins cher quand ses bénéfices sont au sommet.")
    else:
        mmax = max(marges + [m_ttm])
        ratio = m_ttm / mmax if mmax > 0 else None
        ok = None if ratio is None else ratio < BARRE_PIC
        note = f"Secteur cyclique ; max sur {len(marges)} exercices disponibles + TTM."
        if ok is False and len(marges) < 10:
            # Sur 4 ou 5 ans, une entreprise dont la marge progresse chaque année est
            # toujours « au max » : la règle exige 10 ans. On ne conclut pas.
            ok = None
            note += " Au max sur cette courte période, mais la règle exige 10 ans : confirme avec l'historique InvestingPro."
        check("Intouchables", "Pas de cyclique au pic", ok,
              f"marge TTM {pct0(m_ttm)} = {ratio * 100:.0f} % du max" if ratio is not None else "n/d",
              "< 90 % du max (10 ans)", note,
              "Un cyclique paraît le moins cher quand ses bénéfices sont au sommet.")

    # ---------- 2. Qualité ----------
    if fin_co:
        roes = []
        eq = dict(x.get("equity") or [])
        for dt, ni in x.get("net_inc") or []:
            if eq.get(dt) and eq[dt] > 0:
                roes.append(ni / eq[dt])
        q = sum(roes) / len(roes) if roes else None
        check("Qualité", "ROE moyen ≥ 15 %", None if q is None else q >= BARRE_ROIC, pct0(q), "≥ 15 %",
              f"Moyenne sur {len(roes)} exercices (Yahoo).", "La rentabilité durable est la signature d'un avantage concurrentiel.")
    else:
        q = _num(d.get("roic_avg"))
        check("Qualité", "ROIC moyen ≥ 15 %", None if q is None else q >= BARRE_ROIC, pct0(q), "≥ 15 %",
              f"Moyenne sur {d.get('roic_years') or 0} exercices (Yahoo, pas 5 ans pleins si moins).",
              "Un ROIC élevé et stable prouve un avantage concurrentiel réel.")

    # ---------- 3. Croissance retenue ----------
    eps_h = [(dt, v) for dt, v in (x.get("eps_hist") or [])]
    g_hist, hist_note = None, "historique BPA indisponible"
    if len(eps_h) >= 3:
        g_hist = cagr(eps_h[0][1], eps_h[-1][1], len(eps_h) - 1)
        hist_note = f"{x.get('eps_src') or 'BPA'} {eps_h[0][0][:4]}→{eps_h[-1][0][:4]} ({len(eps_h) - 1} ans)"
        if g_hist is None:
            hist_note += " : base négative, non significatif"
    g_fwd, fwd_note = None, "consensus indisponible"
    te, fe = x.get("trailing_eps"), x.get("fwd_eps")
    if te and fe:
        g_fwd = cagr(te, fe, 2)
        fwd_note = "BPA TTM → consensus +1 an (≈ 2 ans, Yahoo n'en donne pas 3)"
    if g_fwd is None and d.get("eps_path"):
        g_fwd = rocky.cagr_parcours(d["eps_path"])
        fwd_note = "parcours consensus disponible (Yahoo)"
    mesures = [m for m in (g_hist, g_fwd) if m is not None]
    g = min(min(mesures), PLAFOND_G) if mesures else None
    limitante = None
    if mesures:
        limitante = "historique" if (g_hist is not None and g_hist == min(mesures)) else "consensus"
    if len(mesures) == 1:
        flags.append("Croissance retenue sur une seule mesure : l'autre est indisponible.")
    val_g = pct(g) if len(mesures) == 2 else (pct(g) + " (une seule mesure, non concluant)" if mesures else "n/d")
    if len(mesures) == 2:
        ok_g = g >= BARRE_G
    elif len(mesures) == 1 and g < BARRE_G:
        ok_g = False  # la 2e mesure ne pourrait que baisser le minimum
        val_g = pct(g) + " (une seule mesure, déjà sous la barre)"
    else:
        ok_g = None
    check("Croissance", "Croissance retenue g ≥ +7 %/an", ok_g,
          val_g, "≥ +7 %/an",
          f"Historique {pct(g_hist)} ({hist_note}) · Consensus {pct(g_fwd)} ({fwd_note}) · retenue : {limitante or 'n/d'}, plafond 25 %.",
          "Prendre la plus basse des deux neutralise l'optimisme des analystes et le piège des cycliques.")

    # ---------- 4. Ancre prix + DCF figé ----------
    ath = x.get("ath")
    decote = (1 - price / ath) if (price and ath) else None
    shares = _num(d.get("shares"))
    dcf = None
    fcf_hist = d.get("fcf_hist") or []  # du plus récent au plus ancien (rocky)
    g_fcf = cagr(fcf_hist[-1], fcf_hist[0], len(fcf_hist) - 1) if len(fcf_hist) >= 3 else None
    g_rev = _num(d.get("rev_growth"))
    g_eps_fwd = g_fwd
    comp = {"revenus forward": g_rev, "BPA forward": g_eps_fwd, "FCF": g_fcf, "BPA historique": g_hist}
    dispo = {k: v for k, v in comp.items() if v is not None}
    revenue = _num(d.get("revenue"))
    if not fin_co and fcf and fcf > 0 and shares and dispo:
        k_min = min(dispo, key=dispo.get)
        g_dcf = min(dispo[k_min], PLAFOND_G)
        val, part_vt = dcf_detail(fcf, g_dcf, net_debt, shares)
        val_m5, _ = dcf_detail(fcf, g_dcf - 0.05, net_debt, shares)
        significatif = not (revenue and fcf / revenue < SEUIL_MARGE_FCF_DCF)
        if val is not None:
            dcf = {"value": val, "g": g_dcf, "g_source": k_min, "vt_share": part_vt,
                   "value_g_moins5": val_m5, "mos": (val / price - 1) if price else None,
                   "significatif": significatif,
                   "mesures": {k: v for k, v in comp.items()}}
            if part_vt is not None and part_vt > 0.80:
                flags.append(f"DCF : la valeur terminale pèse {part_vt * 100:.0f} % (> 80 %).")
    sous_dcf = None
    if dcf and dcf["significatif"] and price:
        sous_dcf = price <= (1 - BARRE_SOUS_DCF) * dcf["value"]
    ok_decote = None if decote is None else decote >= BARRE_DECOTE
    if fin_co:
        ok_ancre = ok_decote
        val_txt = f"décote {pct0(decote)} vs sommet {ath:.2f}" if decote is not None else "n/d"
        note = "Financière : décote seule (DCF non fiable)."
    else:
        branches = [b for b in (ok_decote, sous_dcf) if b is not None]
        ok_ancre = True if any(branches) else (False if branches else None)
        val_txt = (f"décote {pct0(decote)}" if decote is not None else "décote n/d") + " · " + \
                  (f"DCF {dcf['value']:.2f} (prix {((price / dcf['value']) - 1) * 100:+.0f} % vs DCF)" if dcf and dcf["significatif"] else "DCF n/d")
        note = "Décote vs sommet historique (clôtures mensuelles + 52 sem.)."
    check("Prix", "Ancre prix", ok_ancre, val_txt, "décote ≥ 25 % OU ≥ 20 % sous DCF", note,
          "Même une excellente entreprise est un mauvais placement si on la paie trop cher.")

    # ---------- 5. Rendement espéré ----------
    dy = x.get("div_yield") if "div_yield" in x else (_num(d.get("div_yield")) or 0.0)
    bb = -dil if (dil is not None and dil < 0) else 0.0
    pe = _num(d.get("pe_fwd"))
    pes = pe_historiques(eps_h, x.get("closes") or [])
    pe_med = mediane(pes)
    rend = None
    if g is not None and pe and pe > 0:
        ref = [pe, PLAFOND_PE_SORTIE] + ([pe_med] if pe_med else [])
        pe_sortie = min(ref)
        contraction = (pe_sortie / pe) ** (1.0 / HORIZON) - 1
        base = g + dy + bb
        total = base + contraction
        # Prix maximum qui ferait passer la barre de rendement
        cap_m = min([PLAFOND_PE_SORTIE] + ([pe_med] if pe_med else []))
        c_need = BARRE_RENDEMENT - base
        pe_max = None
        if c_need <= 0:
            pe_max = cap_m / ((1 + c_need) ** HORIZON) if c_need > -1 else None
        prix_max_rend = (pe_max * price / pe) if (pe_max and price) else None
        rend = {"g": g, "dy": dy, "bb": bb, "pe_fwd": pe, "pe_med": pe_med, "pe_med_n": len(pes),
                "pe_sortie": pe_sortie, "contraction": contraction, "base": base, "total": total,
                "prix_max": prix_max_rend}
    check("Prix", "Rendement espéré ≥ 12 %/an", None if rend is None else rend["total"] >= BARRE_RENDEMENT,
          pct(rend["total"]) if rend else "n/d", "≥ +12 %/an",
          (f"g {pct(g)} + dividende {pct0(dy)} + rachats nets {pct0(bb)} + contraction {pct(rend['contraction'])} "
           f"(P/E {pe:.1f} → {rend['pe_sortie']:.1f} ; médiane {('%.1f' % pe_med) if pe_med else 'n/d'} sur {len(pes)} exercices)") if rend else "P/E forward ou croissance indisponible",
          "12 % garde une marge au-dessus des ~10,2 %/an nécessaires pour viser 1 M$ en 2043.")

    # ---------- Verdict ----------
    struct = [c for c in checks if c["groupe"] in ("Intouchables", "Qualité", "Croissance")]
    prix_c = [c for c in checks if c["groupe"] == "Prix"]
    echecs_struct = [c["label"] for c in struct if c["ok"] is False]
    structurel_rend = rend is not None and rend["base"] < BARRE_RENDEMENT
    if echecs_struct or structurel_rend:
        verdict = "NON"
        raisons = echecs_struct + (["rendement < 12 % même sans contraction du multiple"] if structurel_rend else [])
        raison = "Échec structurel : " + ", ".join(raisons)
    elif manquants:
        verdict = "À VÉRIFIER"
        raison = "Données manquantes : " + ", ".join(manquants)
    elif any(c["ok"] is False for c in prix_c):
        verdict = "PAS ENCORE"
        raison = "Seul le prix bloque : " + ", ".join(c["label"] for c in prix_c if c["ok"] is False)
    else:
        verdict = "PASSE"
        raison = "Tous les checks passent. Écris la zone de prix et l'invalidation avec l'équipe avant tout achat."

    # Prix maximum pour passer (ancre ET rendement)
    seuils = []
    if ath:
        s_anc = (1 - BARRE_DECOTE) * ath
        if dcf and dcf["significatif"] and not fin_co:
            s_anc = max(s_anc, (1 - BARRE_SOUS_DCF) * dcf["value"])
        seuils.append(s_anc)
    if rend and rend.get("prix_max"):
        seuils.append(rend["prix_max"])
    prix_max = min(seuils) if len(seuils) == 2 else None

    manuels = ["Pas de binaire (client unique, brevet, procès, autorisation) : à juger",
               "Pas d'opacité, qualité du reporting (DSO, créances) : à juger"]
    return {
        "verdict": verdict, "raison": raison, "checks": checks, "flags": flags,
        "manuels": manuels, "dcf": dcf, "rendement": rend, "prix_max": prix_max,
        "financiere": fin_co, "cyclique": cyc, "sommet": ath, "decote": decote,
    }


def fiche_dict(ticker):
    d = rocky.fetch(ticker)
    price = _num(d.get("price"))
    if price is None:
        raise ValueError("aucune donnée Yahoo pour ce symbole (ticker inconnu ou source indisponible)")
    x = complements_v2(ticker, d)
    r = calcule(d, x)
    date = _now()
    rend = r["rendement"]["total"] if r.get("rendement") else None
    journal = " | ".join([
        date[:10], d["ticker"], r["verdict"], f"{price:.2f} {d.get('currency') or ''}".strip(),
        r["raison"], "n/d" if rend is None else f"{rend * 100:+.1f} %/an"])
    out = {
        "ticker": d["ticker"],
        "name": str(d.get("name") or d["ticker"]),
        "price": price,
        "currency": str(d.get("currency") or ""),
        "sector": d.get("sector"),
        "industry": d.get("industry"),
        "earn_date": d.get("earn_date"),
        "journal": journal,
        "date": date,
    }
    out.update(r)
    if x.get("diag_lignes") is not None:
        out["diag_lignes"] = x["diag_lignes"]
    return propre(out)


def propre(o):
    """Rend la fiche sérialisable en JSON strict (NaN/inf -> None, numpy -> float)."""
    if isinstance(o, dict):
        return {str(k): propre(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [propre(v) for v in o]
    if isinstance(o, (str, bool)) or o is None:
        return o
    try:
        f = float(o)
    except (TypeError, ValueError):
        return str(o)
    return None if (f != f or f in (float("inf"), float("-inf"))) else f


def export_json(path, tickers):
    data = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            data = {}
    fiches = data.get("fiches") if isinstance(data.get("fiches"), dict) else {}
    aliases = data.get("aliases") if isinstance(data.get("aliases"), dict) else {}
    for brut in tickers:
        q = " ".join(str(brut).split()).strip()
        if not q:
            continue
        t = rocky.resoudre(q)
        if not rocky.TICKER_RE.match(t):
            print(f"Ignoré (aucun symbole trouvé) : {brut!r}")
            continue
        if t != q.upper():
            aliases[q.upper()] = t
            print(f"« {q} » → {t}")
        fiche, erreur = None, None
        for tentative in (1, 2):
            try:
                fiche = fiche_dict(t)
                erreur = None
                break
            except Exception as e:  # noqa: BLE001
                erreur = e
                if tentative == 1:
                    print(f"{t} : échec ({e}) — nouvelle tentative dans 20 s…")
                    time.sleep(20)
        if fiche is not None:
            fiches[t] = fiche
            print(f"{t} : {fiche['verdict']} — {fiche['raison']}")
        else:
            print(f"Erreur pour {t} : {erreur}")
            old = fiches.get(t)
            if isinstance(old, dict) and old.get("checks"):
                old["erreur_maj"] = str(erreur)
                old["date_tentative"] = _now()
            else:
                fiches[t] = {"ticker": t, "erreur": str(erreur), "date": _now()}
    out = {"updated": _now(), "aliases": aliases, "fiches": fiches}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, allow_nan=False)


def imprime(ticker):
    f = fiche_dict(ticker)
    print(f"\n{f['ticker']} · {f['name']} · {f['price']:.2f} {f['currency']}")
    print(f"VERDICT v2 : {f['verdict']} — {f['raison']}")
    for c in f["checks"]:
        s = "✓" if c["ok"] else ("?" if c["ok"] is None else "✗")
        print(f"  {s} [{c['groupe']}] {c['label']} : {c['val']} (barre {c['barre']})")
        if c["note"]:
            print(f"      {c['note']}")
    if f.get("prix_max"):
        print(f"  Prix maximum pour passer ancre + rendement : {f['prix_max']:.2f} {f['currency']}")
    for fl in f["flags"]:
        print(f"  ! {fl}")
    print(f"  Journal : {f['journal']}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if "--json" in args:
        k = args.index("--json")
        if k + 1 >= len(args):
            sys.exit("Usage : systeme-v2.py --json data-v2.json [TICKERS...]")
        chemin = args[k + 1]
        tickers = rocky.entrees_brutes([t for t in args[:k] + args[k + 2:] if not t.startswith("-")])
        export_json(chemin, tickers or rocky.lire_tickers())
    else:
        for t in [a for a in args if not a.startswith("-")] or ["INTU"]:
            try:
                imprime(t)
            except Exception as e:  # noqa: BLE001
                print(f"Erreur pour {t} : {e}")
