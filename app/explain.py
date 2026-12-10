"""Route explainer: turn SynovAI's stored route tree into steps a student can read.

The poller already saves the `result` of GET /jobs/{id} when a run succeeds (column
`job_result`). This module only reads that JSON. It makes no SynovAI calls.

SynovAI's result shape (schema 1.0):
  {"path_dicts": [route, ...], "max_conf_idx": <index of the best route>}
  route/node = {"smiles", "children": [node, ...], "reference_metadata": {...}, "route_scores": {...} (root only)}
A node with children is the product of one reaction, made from its children. A leaf is a
starting material. reference_metadata holds rxn_type, est_yield, std_yield, top_reagent[]
and top_solvent[] (SMILES), scalabilityindex and confidenceestimate.

Lab-rule flags are hints for the instructor review, not a safety system. They never hide a
step; they mark it so Dr. Baker can look at it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional

from rdkit import Chem, RDLogger
from rdkit.Chem import rdMolDescriptors

RDLogger.DisableLog("rdApp.*")

# --------------------------------------------------------------------------- reaction names

# Exact names for rxn_type strings seen from SynovAI. Anything else goes through _split_words.
RXN_NAMES = {
    "o-bndeprotection": "O-Benzyl deprotection (benzyl ether removal)",
    "n-bndeprotection": "N-Benzyl deprotection",
    "n-cbzdeprotection": "N-Cbz deprotection",
    "n-bocdeprotection": "N-Boc deprotection",
    "n-bocprotection": "N-Boc protection",
    "nitrotoamino": "Nitro to amine reduction",
    "lumiere-barbiermethod": "Lumière–Barbier N-acetylation",
    "carboxylicacid+nitroreaction": "Carboxylic acid + nitro reductive amidation",
    "carboxylicester+nitroreaction": "Carboxylic ester + nitro reductive amidation",
    "etherhydrolysis": "Ether cleavage",
    "methoxytohydroxy": "Methoxy to hydroxy (O-demethylation)",
    "n-acetylation": "N-Acetylation",
    "o-acetylation": "O-Acetylation",
    "o-acdeprotection": "O-Acetyl deprotection (acetate removal)",
    "o-tbdpsdeprotection": "O-TBDPS deprotection (silyl ether removal)",
    "o-tbsdeprotection": "O-TBS deprotection (silyl ether removal)",
    "o-tbsprotection": "O-TBS protection (silyl ether formation)",
    "o-tbdpsprotection": "O-TBDPS protection (silyl ether formation)",
    "silylethersynthesis": "Silyl ether synthesis",
    "williamsonethersynthesis": "Williamson ether synthesis",
}

# Protecting groups and abbreviations kept in their usual capitalisation.
ABBREV = {"bn": "Bn", "ac": "Ac", "boc": "Boc", "cbz": "Cbz", "fmoc": "Fmoc", "pmb": "PMB", "mom": "MOM",
          "thp": "THP", "tbs": "TBS", "tbdms": "TBDMS", "tbdps": "TBDPS", "tips": "TIPS", "tms": "TMS",
          "ts": "Ts", "ms": "Ms", "tf": "Tf", "bz": "Bz", "piv": "Piv", "sn2": "SN2", "sn1": "SN1",
          "snar": "SNAr"}

# Words used to split run-together names like "Reductiveamination" -> "Reductive amination".
WORDS = sorted(set("""
acid acids acetal acetylation acylation addition aldol alcohol aldehyde alkene alkyne alkylation amide
amidation amination amine amino aminolysis anhydride aromatic aryl arylation azide benzyl boronic bromination
buchwald carbonyl carboxylic carbamate chloride chlorination claisen cleavage condensation coupling
cross cyanation cyclization deacetylation deprotection dehydration demethylation diels alder diazotization
elimination enolate epoxidation epoxide ester esterification ether etherification fischer formation
friedel crafts formylation grignard halide halogenation heck horner hydration hydroboration hydrogenation
hydrogenolysis hydrolysis hydroxy hydroxyl iodination imine ketone lactam lactone mannich methoxy
methylation method michael mitsunobu negishi nitration nitrile nitro nucleophilic olefination opening
oxidation ozonolysis protection reaction reduction reductive ring silyl sonogashira substitution
sulfonamide sulfonation sulfonylation suzuki synthesis to transesterification urea wadsworth williamson
wittig wolff kishner with of from and amination saponification acetal ketal ammonolysis
""".split()), key=len, reverse=True)


def readable_rxn(rxn_type: Any) -> str:
    """Make SynovAI's run-together reaction names readable."""
    if not rxn_type or str(rxn_type).strip().lower() in ("none", "null", "unknown"):
        return "Reaction type not given"
    raw = str(rxn_type).strip()
    known = RXN_NAMES.get(raw.lower())
    if known:
        return known
    # Keep separators, split each piece into words.
    pieces = re.split(r"([-+/ ])", raw)
    out = []
    for p in pieces:
        if p in ("-", "+", "/", " ") or not p:
            out.append({"+": " + ", "/": " / "}.get(p, p))
            continue
        out.append(_split_words(p))
    text = "".join(out)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:1].upper() + text[1:]


def _split_words(chunk: str) -> str:
    low = chunk.lower()
    if low in ABBREV:
        return ABBREV[low]
    words: list[str] = []
    i = 0
    # A leading protecting-group abbreviation, e.g. "TBSdeprotection" or "Bndeprotection".
    for ab in sorted(ABBREV, key=len, reverse=True):
        if low.startswith(ab) and any(low[len(ab):].startswith(w) for w in WORDS):
            words.append(ABBREV[ab])
            i = len(ab)
            break
    buf = ""
    while i < len(low):
        w = next((w for w in WORDS if low.startswith(w, i)), None)
        if w:
            if buf:
                words.append(chunk[i - len(buf):i])
                buf = ""
            words.append(w)
            i += len(w)
        else:
            buf += low[i]
            i += 1
    if buf:
        words.append(chunk[len(chunk) - len(buf):])
    # Keep the original first-letter case of a name ("Williamson", "Suzuki").
    if words and chunk[:1].isupper() and words[0].islower():
        words[0] = words[0].capitalize()
    return " ".join(words)


# --------------------------------------------------------------------------- reagent names

_NAMES_BY_SMILES = {
    # solvents
    "O": "water", "CO": "methanol", "CCO": "ethanol", "CC(C)O": "isopropanol", "CC(C)=O": "acetone",
    "CC#N": "acetonitrile", "C1CCOC1": "THF", "CCOCC": "diethyl ether", "ClCCl": "dichloromethane",
    "ClC(Cl)Cl": "chloroform", "CN(C)C=O": "DMF", "CS(C)=O": "DMSO", "c1ccccc1": "benzene",
    "Cc1ccccc1": "toluene", "CCOC(C)=O": "ethyl acetate", "CC(=O)O": "acetic acid", "C1COCCO1": "1,4-dioxane",
    "CCCCCC": "hexane", "COCCOC": "DME", "ClCCCl": "1,2-dichloroethane", "CN1CCCC1=O": "NMP",
    "c1ccncc1": "pyridine", "CC(C)(C)OC": "MTBE",
    # acids / bases / salts
    "Cl": "HCl", "Br": "HBr", "O=S(=O)(O)O": "sulfuric acid", "O=[N+]([O-])O": "nitric acid",
    "OC(=O)C(F)(F)F": "trifluoroacetic acid", "O=C(O)C(F)(F)F": "trifluoroacetic acid",
    "Cc1ccc(S(=O)(=O)O)cc1": "p-toluenesulfonic acid",
    "[Na+].[OH-]": "sodium hydroxide", "O[Na]": "sodium hydroxide", "[Na]O": "sodium hydroxide",
    "O[K]": "potassium hydroxide", "[K+].[OH-]": "potassium hydroxide", "[Li+].[OH-]": "lithium hydroxide",
    "O[Li]": "lithium hydroxide",
    "O=C(O[K])O[K]": "potassium carbonate", "O=C([O-])[O-].[K+].[K+]": "potassium carbonate",
    "O=C(O[Na])O[Na]": "sodium carbonate", "O=C([O-])[O-].[Na+].[Na+]": "sodium carbonate",
    "O=C(O)O[Na]": "sodium bicarbonate", "O=C([O-])O.[Na+]": "sodium bicarbonate",
    "O=C(O[Cs])O[Cs]": "cesium carbonate", "O=C([O-])[O-].[Cs+].[Cs+]": "cesium carbonate",
    "CC(=O)O[Na]": "sodium acetate", "CC(=O)[O-].[Na+]": "sodium acetate",
    "CCN(CC)CC": "triethylamine", "CCN(C(C)C)C(C)C": "DIPEA", "CN(C)c1ccncc1": "DMAP",
    "c1c[nH]cn1": "imidazole", "[H-].[Na+]": "sodium hydride", "[NaH]": "sodium hydride",
    "CC(C)(C)O[K]": "potassium tert-butoxide", "C[O-].[Na+]": "sodium methoxide", "CO[Na]": "sodium methoxide",
    # reagents
    "CC(=O)OC(C)=O": "acetic anhydride", "CC(=O)Cl": "acetyl chloride", "BrCc1ccccc1": "benzyl bromide",
    "ClCc1ccccc1": "benzyl chloride", "BrB(Br)Br": "boron tribromide", "Cl[Sn]Cl": "tin(II) chloride",
    "Cl[Ti](Cl)(Cl)Cl": "titanium(IV) chloride", "CI": "methyl iodide", "IC": "methyl iodide",
    "CCCC[N+](CCCC)(CCCC)CCCC.[Br-]": "tetrabutylammonium bromide (TBAB)",
    "CCCC[N+](CCCC)(CCCC)CCCC.[F-]": "tetrabutylammonium fluoride (TBAF)",
    "CC(C)(C)[Si](C)(C)Cl": "TBS chloride", "CC(C)(C)[Si](Cl)(c1ccccc1)c1ccccc1": "TBDPS chloride",
    "O=C(OC(=O)OC(C)(C)C)OC(C)(C)C": "Boc anhydride", "CC(C)(C)OC(=O)OC(=O)OC(C)(C)C": "Boc anhydride",
    "[BH4-].[Na+]": "sodium borohydride", "[Na+].[BH4-]": "sodium borohydride",
    "[AlH4-].[Li+]": "lithium aluminum hydride", "[Li+].[AlH4-]": "lithium aluminum hydride",
    "[Li][AlH4]": "lithium aluminum hydride",
    "OO": "hydrogen peroxide", "O=C(OO)c1cccc(Cl)c1": "mCPBA",
    "O=C1CCC(=O)N1Br": "NBS", "O=C1CCC(=O)N1Cl": "NCS", "O=S(Cl)Cl": "thionyl chloride",
    "O=C(Cl)C(=O)Cl": "oxalyl chloride", "O=P(Cl)(Cl)Cl": "phosphorus oxychloride",
    "[N-]=[N+]=[N-].[Na+]": "sodium azide", "[Na]N=[N+]=[N-]": "sodium azide",
    "[H][H]": "hydrogen gas (H2)", "[HH]": "hydrogen gas (H2)",
    "NN": "hydrazine", "[NH4+].[Cl-]": "ammonium chloride", "O=C([O-])[NH4+]": "ammonium formate",
    "[NH4+].O=C[O-]": "ammonium formate", "O=C[O-].[NH4+]": "ammonium formate",
    # metals and catalysts
    "[Pd]": "palladium (e.g. Pd/C)", "[Pt]": "platinum", "O=[Pt]=O": "platinum(IV) oxide (Adams' catalyst)",
    "[Ni]": "nickel (e.g. Raney Ni)", "[Rh]": "rhodium", "[Ru]": "ruthenium", "[Fe]": "iron powder",
    "[Zn]": "zinc dust", "[Sn]": "tin", "[Cu]": "copper", "[Mg]": "magnesium",
    "O[Pd]O": "palladium hydroxide (Pearlman's catalyst)", "[OH-].[OH-].[Pd+2]": "palladium hydroxide",
    "CC(=O)O[Pd]OC(C)=O": "palladium(II) acetate",
    "c1ccc([P](c2ccccc2)(c2ccccc2)[Pd]([P](c2ccccc2)(c2ccccc2)c2ccccc2)([P](c2ccccc2)(c2ccccc2)c2ccccc2)[P](c2ccccc2)(c2ccccc2)c2ccccc2)cc1": "Pd(PPh3)4",
    # organometallics
    "[Li]CCCC": "n-butyllithium", "CCCC[Li]": "n-butyllithium", "[Li]C(C)(C)C": "tert-butyllithium",
    "CC(C)(C)[Li]": "tert-butyllithium", "C[Li]": "methyllithium", "[Li]C": "methyllithium",
    "CC(C)[N-]C(C)C.[Li+]": "LDA", "CC(C)N([Li])C(C)C": "LDA",
}


def _canon(smiles: str) -> Optional[str]:
    mol = Chem.MolFromSmiles(smiles)
    return Chem.MolToSmiles(mol) if mol is not None else None


@lru_cache(maxsize=1)
def _canon_names() -> dict[str, str]:
    table: dict[str, str] = {}
    for smi, name in _NAMES_BY_SMILES.items():
        c = _canon(smi)
        if c and c not in table:
            table[c] = name
    return table


@lru_cache(maxsize=2048)
def name_of(smiles: str) -> str:
    """Common name for a reagent/solvent SMILES, or '' if unknown."""
    if not smiles:
        return ""
    if smiles in _NAMES_BY_SMILES:
        return _NAMES_BY_SMILES[smiles]
    c = _canon(smiles)
    if c and c in _canon_names():
        return _canon_names()[c]
    if "." in smiles:  # a mixture such as "O.O" (water) or "CN(C)C=O.ClCCl" (DMF / DCM)
        parts = []
        for piece in smiles.split("."):
            n = name_of(piece)
            if not n:
                return ""
            if n not in parts:
                parts.append(n)
        return " / ".join(parts)
    return ""


@lru_cache(maxsize=2048)
def formula_of(smiles: str) -> str:
    mol = Chem.MolFromSmiles(smiles)
    return rdMolDescriptors.CalcMolFormula(mol) if mol is not None else ""


def chem_label(smiles: str) -> dict:
    name = name_of(smiles)
    return {"smiles": smiles, "name": name, "formula": "" if name else formula_of(smiles)}


# --------------------------------------------------------------------------- lab-rule flags

HYDROGENATION_METALS = {"Pd", "Pt", "Ni", "Rh", "Ru", "Ir"}
HYDROGENATION_WORDS = ("nitrotoamino", "nitro to amin", "bndeprotection", "benzyl deprotection", "cbzdeprotection",
                       "debenzyl", "hydrogenation", "hydrogenolysis", "reduction", "nitroreaction",
                       "reductive", "alkenetoalkane", "alkynetoalkene")
TRANSFER_H_DONORS = {"ammonium formate", "hydrazine"}
LETHAL_GASES = {  # canonical SMILES -> name
    "C#N": "hydrogen cyanide (HCN)", "O=C(Cl)Cl": "phosgene", "N#CCl": "cyanogen chloride",
    "ClCl": "chlorine gas", "FF": "fluorine gas", "S": "hydrogen sulfide", "[C-]#[O+]": "carbon monoxide",
    "C=[N+]=[N-]": "diazomethane", "O=C(OC(Cl)(Cl)Cl)OC(Cl)(Cl)Cl": "triphosgene (phosgene source)",
    "ClC(Cl)(Cl)OC(=O)Cl": "diphosgene (phosgene source)", "[AsH3]": "arsine", "P": "phosphine",
}
_PEROXIDE_OK = {"OO", "O=C(OO)c1cccc(Cl)c1"}  # hydrogen peroxide, mCPBA: common in teaching labs


@lru_cache(maxsize=1)
def _lethal_canon() -> dict[str, str]:
    return {c: n for s, n in LETHAL_GASES.items() if (c := _canon(s))}


@lru_cache(maxsize=1)
def _peroxide_ok_canon() -> set[str]:
    return {c for s in _PEROXIDE_OK if (c := _canon(s))}


_PATTERNS: dict[str, Any] = {}


def _pat(smarts: str):
    p = _PATTERNS.get(smarts)
    if p is None:
        p = _PATTERNS[smarts] = Chem.MolFromSmarts(smarts)
    return p


@lru_cache(maxsize=4096)
def hazards_of(smiles: str) -> tuple[tuple[str, str], ...]:
    """(code, plain-English reason) for one molecule that breaks a lab hard rule."""
    out: list[tuple[str, str]] = []
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return ()
    canon = Chem.MolToSmiles(mol)
    for piece in canon.split("."):
        if piece in _lethal_canon():
            out.append(("lethal_gas", f"{_lethal_canon()[piece]} is a lethal gas or releases one"))
    if "#N" in canon and (mol.HasSubstructMatch(_pat("[C-]#N")) or mol.HasSubstructMatch(_pat("[Na,K,Cu,Zn]C#N"))):
        out.append(("lethal_gas", "cyanide salt; releases HCN gas with acid"))
    syms = {a.GetSymbol() for a in mol.GetAtoms()}
    # Pyrophorics: organolithiums, organoaluminums, dialkylzincs, LiAlH4, white phosphorus.
    for metal, label in (("Li", "organolithium"), ("Al", "organoaluminum"), ("Zn", "organozinc"),
                         ("B", "trialkylborane")):
        if metal in syms:
            pat = "[#3]-[#6]" if metal == "Li" else (
                "[#13]-[#6]" if metal == "Al" else ("[#30](-[#6])-[#6]" if metal == "Zn" else "[#5](-[CX4])(-[CX4])-[CX4]"))
            if mol.HasSubstructMatch(_pat(pat)):
                out.append(("pyrophoric", f"{label} reagent; pyrophoric (catches fire in air)"))
    if {"Li", "Al"} <= syms and mol.GetNumAtoms() <= 3 and not mol.HasSubstructMatch(_pat("[#13]-[#6]")):
        out.append(("pyrophoric", "lithium aluminum hydride (LiAlH4); reacts violently with water and can ignite"))
    if canon in ("P1P2P1P2", "P12P3P1P32"):
        out.append(("pyrophoric", "white phosphorus; pyrophoric"))
    # Explosive / shock-sensitive groups.
    if mol.HasSubstructMatch(_pat("[N-]=[N+]=N")) or mol.HasSubstructMatch(_pat("N=[N+]=[N-]")):
        out.append(("explosive", "azide; can be shock-sensitive or explosive"))
    if mol.HasSubstructMatch(_pat("[C]=[N+]=[N-]")) or mol.HasSubstructMatch(_pat("[C-][N+]#N")):
        out.append(("explosive", "diazo compound; explosive and toxic"))
    if mol.HasSubstructMatch(_pat("Cl(=O)(=O)(=O)[O,O-]")):
        out.append(("explosive", "perchlorate; strong oxidizer, can explode"))
    if len(mol.GetSubstructMatches(_pat("[N+](=O)[O-]"))) + len(mol.GetSubstructMatches(_pat("N(=O)=O"))) >= 3:
        out.append(("explosive", "three or more nitro groups (polynitro); can be explosive"))
    if mol.HasSubstructMatch(_pat("O-O")) and canon not in _peroxide_ok_canon():
        out.append(("explosive", "organic peroxide; can be shock-sensitive"))
    if mol.HasSubstructMatch(_pat("[CX2]#[CX2]-[Ag,Cu]")) or mol.HasSubstructMatch(_pat("C=N-[O-,O]-[Hg,Ag]")):
        out.append(("explosive", "heavy-metal acetylide or fulminate; explosive"))
    if mol.HasSubstructMatch(_pat("[N+](=O)([O-])O[CX4]")) and len(mol.GetSubstructMatches(_pat("[N+](=O)([O-])O[CX4]"))) >= 2:
        out.append(("explosive", "polynitrate ester; explosive"))
    return tuple(dict.fromkeys(out))  # keep order, drop repeats


def step_flags(rxn_type: str, reagents: list[str], solvents: list[str], product: str, reactants: list[str]) -> list[dict]:
    """Lab-rule flags for one step. Every flag means 'Dr. Baker will review', never 'hidden'."""
    flags: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(code: str, title: str, detail: str) -> None:
        if (code, detail) not in seen:
            seen.add((code, detail))
            flags.append({"code": code, "title": title, "detail": detail})

    rt = (rxn_type or "").lower().replace(" ", "")
    metals = set()
    for smi in reagents:
        mol = Chem.MolFromSmiles(smi)
        if mol is not None:
            metals |= {a.GetSymbol() for a in mol.GetAtoms()} & HYDROGENATION_METALS
    has_h2 = any(_canon(s) == "[H][H]" for s in reagents)
    transfer = any(name_of(s) in TRANSFER_H_DONORS for s in reagents)
    if has_h2 or (metals and any(w.replace(" ", "") in rt for w in HYDROGENATION_WORDS) and not transfer):
        cat = ", ".join(sorted(metals)) if metals else "H2"
        add("hydrogenation", "Hydrogen gas (catalytic hydrogenation)",
            f"This step uses a {cat} catalyst for a reduction, which normally needs H2 gas, often under pressure. "
            "Pressurized hydrogen is not allowed in our lab. An H2-free reduction (for example Fe or SnCl2 with acid, "
            "or transfer hydrogenation with ammonium formate) may be swapped in.")
    titles = {"pyrophoric": "Pyrophoric reagent", "explosive": "Explosive or shock-sensitive",
              "lethal_gas": "Lethal gas"}
    for role, smis in (("reagent", reagents), ("solvent", solvents), ("intermediate", [product]),
                       ("starting material", reactants)):
        for smi in smis:
            for code, why in hazards_of(smi):
                nm = name_of(smi) or smi
                add(code, titles[code], f"{role.capitalize()} {nm}: {why}.")
    return flags


# --------------------------------------------------------------------------- route tree -> steps

@dataclass
class Step:
    number: int
    product: str
    reactants: list[dict]          # {"smiles", "from_step": int|None}
    rxn_type: str
    reaction: str
    reagents: list[dict]
    solvents: list[dict]
    est_yield: Optional[float]
    std_yield: Optional[float]
    scalability: Optional[float]
    confidence: Optional[float]
    has_reference: bool
    ref_count: int = 0
    flags: list[dict] = field(default_factory=list)
    is_final: bool = False


@dataclass
class Route:
    index: int                     # SynovAI's position, 0-based
    number: int                    # shown to people: index + 1, matches SynovAI's order
    is_best: bool
    target: str
    steps: list[Step]
    starting_materials: list[str]
    average_confidence: Optional[float]
    average_scalability: Optional[float]
    no_reference_count: Optional[int]
    overall_yield: Optional[float]

    @property
    def flags(self) -> list[dict]:
        return [f for s in self.steps for f in s.flags]

    @property
    def flagged_steps(self) -> list[int]:
        return [s.number for s in self.steps if s.flags]

    @property
    def total_references(self) -> int:
        return sum(s.ref_count for s in self.steps)


def _num(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def _strs(v: Any) -> list[str]:
    return [s for s in v if isinstance(s, str) and s] if isinstance(v, list) else []


def build_route(tree: dict, index: int, is_best: bool) -> Route:
    steps: list[Step] = []
    starting: list[str] = []

    def walk(node: dict, depth: int) -> Optional[int]:
        """Post-order: children's steps come first, so steps read forward. Returns this node's step number."""
        if depth > 60 or not isinstance(node, dict):
            return None
        smiles = node.get("smiles") or ""
        kids = [k for k in (node.get("children") or []) if isinstance(k, dict)]
        if not kids:
            if smiles and smiles not in starting:
                starting.append(smiles)
            return None
        reactants = []
        for k in kids:
            reactants.append({"smiles": k.get("smiles") or "", "from_step": walk(k, depth + 1)})
        md = node.get("reference_metadata") if isinstance(node.get("reference_metadata"), dict) else {}
        rxn = md.get("rxn_type")
        reagents, solvents = _strs(md.get("top_reagent")), _strs(md.get("top_solvent"))
        raw_yield = _num(md.get("est_yield"))
        est_yield = min(100.0, max(0.0, raw_yield)) if raw_yield is not None else None
        ref_ids = md.get("internal_reference_index")
        ref_strs = md.get("references")
        if isinstance(ref_ids, list):
            ref_count = len(ref_ids)
        elif isinstance(ref_strs, list):
            ref_count = len(ref_strs)
        else:
            ref_count = 0
        step = Step(number=len(steps) + 1, product=smiles, reactants=reactants,
                    rxn_type=str(rxn or ""), reaction=readable_rxn(rxn),
                    reagents=[chem_label(s) for s in reagents], solvents=[chem_label(s) for s in solvents],
                    est_yield=est_yield, std_yield=_num(md.get("std_yield")),
                    scalability=_num(md.get("scalabilityindex")), confidence=_num(md.get("confidenceestimate")),
                    has_reference=bool(md), ref_count=ref_count)
        step.flags = step_flags(step.rxn_type, reagents, solvents, smiles, [r["smiles"] for r in reactants])
        steps.append(step)
        return step.number

    walk(tree, 0)
    if steps:
        steps[-1].is_final = True
    scores = tree.get("route_scores") if isinstance(tree.get("route_scores"), dict) else {}
    yields = [s.est_yield for s in steps]
    overall = None
    if steps and all(y is not None for y in yields):
        overall = 100.0
        for y in yields:
            overall *= max(0.0, min(100.0, y)) / 100.0
    nrc = scores.get("no_reference_count")
    return Route(index=index, number=index + 1, is_best=is_best, target=tree.get("smiles") or "", steps=steps,
                 starting_materials=starting, average_confidence=_num(scores.get("average_confidence")),
                 average_scalability=_num(scores.get("average_scalability")),
                 no_reference_count=int(nrc) if isinstance(nrc, (int, float)) else None, overall_yield=overall)


def parse_result(data: Any) -> dict:
    """Stored job_result (JSON text or dict) -> {"routes": [Route, ...], "best": Route|None, "total": n}.

    The best route (max_conf_idx) comes first; the rest keep SynovAI's order. Unknown shapes give no routes.
    """
    empty = {"routes": [], "best": None, "total": 0, "flagged_routes": 0, "compare_data": []}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return empty
    if isinstance(data, dict) and isinstance(data.get("result"), dict) and "path_dicts" not in data:
        data = data["result"]  # the whole GET /jobs answer was stored
    if not isinstance(data, dict) or not isinstance(data.get("path_dicts"), list):
        return empty
    trees = [t for t in data["path_dicts"] if isinstance(t, dict)]
    best_idx = data.get("max_conf_idx")
    if not isinstance(best_idx, int) or not 0 <= best_idx < len(trees):
        best_idx = 0
    routes = [build_route(t, i, i == best_idx) for i, t in enumerate(trees)]
    routes = [r for r in routes if r.steps] or routes
    routes.sort(key=lambda r: (not r.is_best, r.index))
    compare_data = [
        {
            "number": r.number,
            "is_best": r.is_best,
            "steps_count": len(r.steps),
            "overall_yield": round(r.overall_yield, 1) if r.overall_yield is not None else None,
            "confidence": round(r.average_confidence, 2) if r.average_confidence is not None else None,
            "scalability": round(r.average_scalability, 2) if r.average_scalability is not None else None,
            "no_ref": r.no_reference_count or 0,
            "total_refs": r.total_references,
            "flagged": bool(r.flags),
            "flagged_steps": r.flagged_steps,
            "flag_titles": list(dict.fromkeys(f["title"] for f in r.flags)),
            "reactions": [s.reaction for s in r.steps],
            "starting_materials": [{"smiles": s, "label": name_of(s) or formula_of(s) or s} for s in r.starting_materials],
        }
        for r in routes
    ]
    return {"routes": routes, "best": routes[0] if routes else None, "total": len(routes),
            "flagged_routes": sum(1 for r in routes if r.flags), "compare_data": compare_data}
