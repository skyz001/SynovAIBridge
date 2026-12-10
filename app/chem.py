"""Chemistry checks: SMILES parses (RDKit) and matches the molecule name (PubChem InChIKey).

This catches bot mistakes. It is NOT a safety filter.

Name check: the name is looked up on PubChem. If PubChem doesn't know the name, the
structure is looked up instead (by InChIKey, whole SMILES and then its largest piece, so
salts work) and the name is compared with PubChem's names for that structure.

Name check (NAME_CHECK):
  warn  - name resolves to a different structure -> block; PubChem can't resolve the name -> warning only
  block - same, but an unresolvable name also blocks
  off   - skip the name check
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import quote

import httpx
from rdkit import Chem, RDLogger
from rdkit.Chem import rdMolDescriptors
from rdkit.Chem.Draw import rdMolDraw2D

RDLogger.DisableLog("rdApp.*")
log = logging.getLogger(__name__)

PUBCHEM_URL = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/{}/property/InChIKey,IsomericSMILES,CanonicalSMILES/JSON"
PUBCHEM_SYNONYMS_URL = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/inchikey/{}/synonyms/JSON"
PUBCHEM_IUPAC_URL = "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/inchikey/{}/property/IUPACName/JSON"


@dataclass
class NameLookup:
    status: str  # found | not_found | error
    inchikeys: list[str] = field(default_factory=list)
    smiles: list[str] = field(default_factory=list)
    detail: str = ""


NameResolver = Callable[[str], NameLookup]


@dataclass
class StructureLookup:
    status: str  # found | not_found | error
    names: list[str] = field(default_factory=list)  # PubChem's synonyms and IUPAC names, common name first
    detail: str = ""


StructureResolver = Callable[[str], StructureLookup]  # InChIKey -> names


def pubchem_structure_resolver(inchikey: str, timeout: float = 8.0) -> StructureLookup:
    """Look up PubChem's names for a structure. Only the InChIKey (a hash) goes in the URL."""
    key = quote(inchikey, safe="")
    names: list[str] = []
    try:
        r = httpx.get(PUBCHEM_SYNONYMS_URL.format(key), timeout=timeout)
        if r.status_code == 404:
            return StructureLookup("not_found", detail="PubChem doesn't know this structure")
        if r.status_code != 200:
            return StructureLookup("error", detail=f"PubChem returned HTTP {r.status_code}")
        for info in r.json()["InformationList"]["Information"]:
            names.extend(info.get("Synonym") or [])
        r2 = httpx.get(PUBCHEM_IUPAC_URL.format(key), timeout=timeout)
        if r2.status_code == 200:
            names.extend(p["IUPACName"] for p in r2.json()["PropertyTable"]["Properties"] if p.get("IUPACName"))
    except httpx.HTTPError:
        return StructureLookup("error", detail="PubChem couldn't be reached")
    except (ValueError, KeyError, TypeError):
        return StructureLookup("error", detail="Unexpected PubChem response")
    return StructureLookup("found", names) if names else StructureLookup("not_found", detail="No names for this structure")


def _norm_name(s: str) -> str:
    """Compare names ignoring case, spaces and punctuation: 'sodium;4-[[4-(x)]]' == 'Sodium 4-{[4-(x)]}'."""
    return "".join(ch for ch in s.lower() if ch.isalnum())


def _parent(mol):
    """Largest piece of a multi-piece SMILES (drops counter-ions like Na+ or Cl-)."""
    frags = Chem.GetMolFrags(mol, asMols=True)
    return max(frags, key=lambda m: m.GetNumHeavyAtoms()) if len(frags) > 1 else None


def pubchem_resolver(name: str, timeout: float = 8.0) -> NameLookup:
    """Look up a compound name on PubChem. The name (never SMILES) goes in the URL."""
    url = PUBCHEM_URL.format(quote(name, safe=""))
    try:
        r = httpx.get(url, timeout=timeout)
    except httpx.HTTPError as exc:
        return NameLookup("error", detail="PubChem couldn't be reached")
    if r.status_code == 404:
        return NameLookup("not_found", detail="PubChem doesn't know this name")
    if r.status_code != 200:
        return NameLookup("error", detail=f"PubChem returned HTTP {r.status_code}")
    try:
        props = r.json()["PropertyTable"]["Properties"]
        keys = sorted({p["InChIKey"] for p in props if p.get("InChIKey")})
        smis: list[str] = []
        for p in props:
            smi = p.get("SMILES") or p.get("IsomericSMILES") or p.get("CanonicalSMILES") or p.get("ConnectivitySMILES")
            if smi and smi not in smis:
                smis.append(smi)
    except (ValueError, KeyError, TypeError):
        return NameLookup("error", detail="Unexpected PubChem response")
    return NameLookup("found", keys, smis) if keys else NameLookup("not_found", detail="No structure for this name")


def _main_heavy_atoms(mol) -> int:
    """Heavy atom count of the largest fragment (ignores counter-ions like Na+ or Cl-)."""
    p = _parent(mol)
    return (p if p is not None else mol).GetNumHeavyAtoms()


def _apply_mol(res: ChemResult, mol) -> tuple[object, str]:
    res.canonical_smiles = Chem.MolToSmiles(mol)
    res.inchikey = Chem.MolToInchiKey(mol) or ""
    res.formula = rdMolDescriptors.CalcMolFormula(mol)
    res.svg = mol_svg(mol)
    parent = _parent(mol)
    parent_key = (Chem.MolToInchiKey(parent) or "") if parent is not None else ""
    return parent, parent_key


def _first_valid_mol(smiles_list: list[str]):
    for s in smiles_list:
        m = Chem.MolFromSmiles(s) if s else None
        if m is not None and m.GetNumAtoms() > 0:
            return m
    return None


@dataclass
class ChemResult:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    canonical_smiles: str = ""
    inchikey: str = ""
    formula: str = ""
    svg: str = ""
    name_check: str = "skipped"  # match | auto_fixed | stereo_differs | mismatch | unverified | skipped


def mol_svg(mol, width: int = 360, height: int = 260, background: bool = False) -> str:
    d = rdMolDraw2D.MolDraw2DSVG(width, height)
    d.drawOptions().clearBackground = background
    rdMolDraw2D.PrepareAndDrawMolecule(d, mol)
    d.FinishDrawing()
    svg = d.GetDrawingText()
    return svg[svg.find("<svg"):]  # drop the XML prolog so it can be inlined


def check(smiles: str, name: str, mode: str = "warn", resolver: Optional[NameResolver] = None,
          structure_resolver: Optional[StructureResolver] = None, *, auto_fix: bool = False) -> ChemResult:
    res = ChemResult(ok=False)
    mol = Chem.MolFromSmiles(smiles)
    if mol is None or mol.GetNumAtoms() == 0:
        if auto_fix and mode != "off":
            lookup = (resolver or pubchem_resolver)(name)
            fixed = _first_valid_mol(lookup.smiles) if lookup.status == "found" else None
            if fixed is not None:
                _apply_mol(res, fixed)
                res.name_check = "auto_fixed"
                res.warnings.append(
                    f"The bot's SMILES had a syntax error, so SynovAIBridge automatically loaded PubChem's "
                    f"verified structure for '{name}'. Check the drawing on the left before submitting."
                )
                res.ok = True
                return res
        res.errors.append("The SMILES can't be read as a molecule. Ask the bot to check the SMILES and print a new block.")
        return res

    parent, parent_key = _apply_mol(res, mol)
    if parent is not None:
        res.warnings.append("The SMILES has more than one piece (for example a salt or counter-ion). Check this is intended.")

    if mode == "off":
        res.ok = True
        return res

    if structure_resolver is None:
        # Real PubChem only when the name lookup is real too (tests inject both).
        structure_resolver = pubchem_structure_resolver if resolver is None else (lambda k: StructureLookup("not_found"))
    lookup = (resolver or pubchem_resolver)(name)
    if lookup.status == "not_found":
        names_lookup = _structure_names(structure_resolver, [res.inchikey, parent_key])
        if names_lookup.status == "found":
            wanted = _norm_name(name)
            if wanted and any(_norm_name(n) == wanted for n in names_lookup.names):
                res.name_check = "match"
                res.ok = not res.errors
                return res
            lookup = NameLookup("not_found", detail=(
                f"PubChem doesn't know this name; it knows this structure as '{names_lookup.names[0]}'"))
    if lookup.status == "found":
        skeletons = {k[:14] for k in (res.inchikey, parent_key) if k}
        if res.inchikey in lookup.inchikeys or (parent_key and parent_key in lookup.inchikeys):
            res.name_check = "match"
        elif any(k[:14] in skeletons for k in lookup.inchikeys):
            # Same skeleton, different stereo, charge/protonation or salt form.
            res.name_check = "stereo_differs"
            res.warnings.append(
                f"'{name}' has the same skeleton as this SMILES but differs in stereochemistry, charge or salt form. "
                "Check the structure drawing is the exact form you want."
            )
        else:
            fixed = _first_valid_mol(lookup.smiles) if auto_fix else None
            if fixed is not None:
                ha_bot = _main_heavy_atoms(mol)
                ha_pub = _main_heavy_atoms(fixed)
                size_ratio = min(ha_bot, ha_pub) / max(ha_bot, ha_pub, 1)
                if size_ratio >= 0.60:
                    # Likely a bot SMILES typo (wrong substituent position, ring closure, etc.): auto-fix from PubChem.
                    res.warnings = [w for w in res.warnings if "more than one piece" not in w]
                    fixed_parent, _ = _apply_mol(res, fixed)
                    if fixed_parent is not None:
                        res.warnings.append("The SMILES has more than one piece (for example a salt or counter-ion). Check this is intended.")
                    res.name_check = "auto_fixed"
                    res.warnings.append(
                        f"The bot's SMILES had a small mismatch for '{name}', so SynovAIBridge automatically "
                        f"replaced it with PubChem's verified structure for '{name}'. Check the drawing on the left before submitting."
                    )
                    res.ok = True
                    return res
                # Wildly different sizes (e.g. an abbreviation collision like "DCM" solvent vs OLED dye):
                # keep the bot's structure in warn mode so students aren't blocked or given the wrong molecule.
                if mode == "warn":
                    names_lookup = _structure_names(structure_resolver, [res.inchikey, parent_key])
                    hint = f" (PubChem knows this structure as '{names_lookup.names[0]}')" if names_lookup.status == "found" and names_lookup.names else ""
                    res.name_check = "mismatch"
                    res.warnings.append(
                        f"PubChem maps the name '{name}' to a much different-sized molecule, so SynovAIBridge kept "
                        f"the bot's structure{hint}. Verify the drawing on the left is your intended target."
                    )
                    res.ok = True
                    return res

            res.name_check = "mismatch"
            names_lookup = _structure_names(structure_resolver, [res.inchikey, parent_key])
            hint = f" (PubChem knows this structure as '{names_lookup.names[0]}')" if names_lookup.status == "found" and names_lookup.names else ""
            res.errors.append(
                f"The SMILES doesn't match the molecule name '{name}'{hint}. Ask the bot to check that "
                "MOLECULE_NAME and SMILES describe the same molecule (using the full unambiguous name, not an abbreviation), then print a new block."
            )
    else:
        res.name_check = "unverified"
        msg = (f"Couldn't confirm that the SMILES matches the name '{name}' ({lookup.detail}). "
               "Check the structure drawing carefully before submitting.")
        (res.errors if mode == "block" else res.warnings).append(msg)

    res.ok = not res.errors
    return res


def _structure_names(resolver: StructureResolver, keys: list[str]) -> StructureLookup:
    """Names for the first of these InChIKeys (whole SMILES, then its largest piece) that PubChem knows."""
    last = StructureLookup("not_found")
    for k in dict.fromkeys(k for k in keys if k):
        try:
            last = resolver(k)
        except Exception:  # never let the fallback break a submission
            log.exception("structure lookup failed")
            last = StructureLookup("error")
        if last.status == "found":
            return last
    return last
