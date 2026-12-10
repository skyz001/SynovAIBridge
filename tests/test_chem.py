from rdkit import Chem as _Chem

from app import chem
from tests.conftest import NAMES, rdkit_resolver

R = rdkit_resolver(NAMES)


def test_match():
    r = chem.check("CCN(CC)CCOC(=O)c1ccc(N)cc1", "procaine", "warn", R)
    assert r.ok and r.name_check == "match" and r.svg.startswith("<svg") and r.formula == "C13H20N2O2"


def test_bad_smiles():
    r = chem.check("C1CC(", "procaine", "warn", R)
    assert not r.ok and "can't be read" in r.errors[0]


def test_mismatch_blocks():
    r = chem.check("CC(=O)Oc1ccccc1C(=O)O", "procaine", "warn", R)
    assert not r.ok and r.name_check == "mismatch"


def test_unknown_name_warns_in_warn_mode():
    r = chem.check("CCO", "my special molecule", "warn", R)
    assert r.ok and r.name_check == "unverified" and r.warnings


def test_unknown_name_blocks_in_block_mode():
    r = chem.check("CCO", "my special molecule", "block", R)
    assert not r.ok


def test_stereo_differs_is_warning():
    r = chem.check("C[C@@H](N)C(=O)O", "L-alanine", "warn", R)  # D-alanine
    assert r.ok and r.name_check == "stereo_differs"


def test_off():
    r = chem.check("CCO", "anything", "off", R)
    assert r.ok and r.name_check == "skipped"


def test_salt_warning():
    r = chem.check("CCN(CC)CCOC(=O)c1ccc(N)cc1.Cl", "procaine hydrochloride", "off")
    assert r.ok and any("more than one piece" in w for w in r.warnings)


# Structure fallback when PubChem doesn't know the name.

MO = "CN(C)c1ccc(N=Nc2ccc(S(=O)(=O)[O-])cc2)cc1.[Na+]"
MO_ACID = "CN(C)c1ccc(N=Nc2ccc(S(=O)(=O)O)cc2)cc1"


def _structures(table):
    """Fake PubChem structure lookup: InChIKey -> names."""
    keys = {_Chem.MolToInchiKey(_Chem.MolFromSmiles(s)): names for s, names in table.items()}

    def resolve(key):
        names = keys.get(key)
        return chem.StructureLookup("found", names) if names else chem.StructureLookup("not_found")
    return resolve


S = _structures({MO: ["Methyl orange", "sodium;4-[[4-(dimethylamino)phenyl]diazenyl]benzenesulfonate"]})


def test_unknown_name_confirmed_by_structure_synonyms():
    r = chem.check(MO, "sodium 4-{[4-(dimethylamino)phenyl]diazenyl}benzenesulfonate", "warn", R, S)
    assert r.ok and r.name_check == "match"


def test_unknown_name_falls_back_to_parent_of_salt():
    s = _structures({MO_ACID: ["4-[[4-(dimethylamino)phenyl]diazenyl]benzenesulfonic acid", "Helianthin"]})
    r = chem.check(MO.replace(".[Na+]", ".[K+]"), "helianthin", "warn", R, s)
    # Potassium salt isn't known, but its largest piece is the anion, not the acid: stays unverified.
    assert r.ok and r.name_check == "unverified"
    r = chem.check(MO_ACID + ".Cl", "helianthin", "warn", R, s)
    assert r.ok and r.name_check == "match"


def test_structure_known_but_name_different_stays_unverified_and_names_it():
    r = chem.check(MO, "totally different dye", "warn", R, S)
    assert r.ok and r.name_check == "unverified"
    assert any("Methyl orange" in w for w in r.warnings)


def test_structure_fallback_respects_block_mode():
    r = chem.check(MO, "totally different dye", "block", R, S)
    assert not r.ok


def test_structure_lookup_error_is_harmless():
    def boom(key):
        raise RuntimeError("network down")
    r = chem.check(MO, "some dye", "warn", R, boom)
    assert r.ok and r.name_check == "unverified"


def test_name_found_as_free_base_salt_smiles_matches():
    r = chem.check("CCN(CC)CCOC(=O)c1ccc(N)cc1.Cl", "procaine", "warn", R)
    assert r.ok and r.name_check == "match"


def test_mismatch_includes_known_structure_name_hint():
    r = chem.check(MO, "procaine", "warn", R, S)
    assert not r.ok and r.name_check == "mismatch"
    assert "Methyl orange" in r.errors[0]


def test_auto_fix_replaces_bot_smiles_typo_from_pubchem():
    def resolver_with_smiles(name):
        # PubChem knows Indigo carmine (5,5'-disulfonate)
        smi = "O=C1C(=C2Nc3ccc(S(=O)(=O)[O-])cc3C2=O)Nc2ccc(S(=O)(=O)[O-])cc21.[Na+].[Na+]"
        mol = _Chem.MolFromSmiles(smi)
        return chem.NameLookup("found", [_Chem.MolToInchiKey(mol)], [smi])

    # Bot wrote a slightly wrong substituent position (same heavy atom count -> auto-fix!)
    bot_typo = "O=C1c2cc(S(=O)(=O)[O-])ccc2N/C1=C1/Nc2ccc(S(=O)(=O)[O-])cc2C1=O.[Na+].[Na+]"
    r = chem.check(bot_typo, "Indigo carmine", "warn", resolver_with_smiles, auto_fix=True)
    assert r.ok and r.name_check == "auto_fixed"
    assert any("automatically replaced" in w for w in r.warnings)

    # Bot wrote an unparseable SMILES -> auto-fix directly from PubChem
    r2 = chem.check("C1CC(", "Indigo carmine", "warn", resolver_with_smiles, auto_fix=True)
    assert r2.ok and r2.name_check == "auto_fixed" and r2.canonical_smiles


def test_auto_fix_does_not_overwrite_large_dye_with_small_abbreviation_solvent():
    def dcm_resolver(name):
        mol = _Chem.MolFromSmiles("ClCCl")
        return chem.NameLookup("found", [_Chem.MolToInchiKey(mol)], ["ClCCl"])

    oled_dye = "O1C(C)=CC(=C(C#N)C#N)C=C1/C=C/c1ccc(N(C)C)cc1"
    r = chem.check(oled_dye, "DCM", "warn", dcm_resolver, auto_fix=True)
    assert r.ok and r.name_check == "mismatch"
    assert r.canonical_smiles != "ClCCl"  # kept the OLED dye, didn't replace with solvent!
    assert any("kept the bot's structure" in w for w in r.warnings)

