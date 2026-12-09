"""Route explainer: SynovAI's stored route tree -> readable forward steps with lab-rule flags.

Trees here are small, made-up examples in SynovAI's result shape (path_dicts / max_conf_idx).
"""
import json

from app import explain


def md(rxn, reagents=(), solvents=(), y=80, sd=10, scal=8, conf=9):
    return {"rxn_type": rxn, "est_yield": y, "std_yield": sd, "top_reagent": list(reagents),
            "top_solvent": list(solvents), "scalabilityindex": scal, "confidenceestimate": conf}


def leaf(smiles):
    return {"smiles": smiles}


def node(smiles, children, meta=None, scores=None):
    n = {"smiles": smiles, "children": children}
    if meta is not None:
        n["reference_metadata"] = meta
    if scores is not None:
        n["route_scores"] = scores
    return n


SCORES = {"average_confidence": 9.5, "no_reference_count": 0, "average_scalability": 8.2}

# Two steps: ester formation, then an H2/Pd nitro reduction gives the target.
HYDROGENATION_ROUTE = node("CCOC(=O)c1ccc(N)cc1", [
    node("CCOC(=O)c1ccc([N+](=O)[O-])cc1", [leaf("O=C(O)c1ccc([N+](=O)[O-])cc1"), leaf("CCO")],
         md("Fischeresterification", ["O=S(=O)(O)O"], ["CCO"], 90, 5)),
], md("Nitrotoamino", ["[Pd]"], ["CO"], 85, 12), SCORES)

# One step with an organolithium.
LITHIUM_ROUTE = node("CC(O)c1ccccc1", [leaf("O=Cc1ccccc1")], md("Grignardaddition", ["C[Li]"], ["C1CCOC1"], 70, 20),
                     {"average_confidence": 8, "no_reference_count": 0, "average_scalability": 7})

# One step, no hazards, and a reaction type SynovAI left empty.
PLAIN_ROUTE = node("CC(=O)Oc1ccccc1C(=O)O", [leaf("O=C(O)c1ccccc1O"), leaf("CC(=O)OC(C)=O")],
                   md(None, ["c1ccncc1"], ["O.O"], 75, 8), {"average_confidence": 10, "no_reference_count": 1,
                                                          "average_scalability": 9})


def result(*routes, best=0):
    return {"path_dicts": list(routes), "max_conf_idx": best}


def test_steps_read_forward_from_starting_materials():
    r = explain.build_route(HYDROGENATION_ROUTE, 0, True)
    assert [s.number for s in r.steps] == [1, 2]
    assert r.steps[0].product == "CCOC(=O)c1ccc([N+](=O)[O-])cc1"
    assert r.steps[1].is_final and r.steps[1].product == r.target
    assert r.steps[1].reactants == [{"smiles": "CCOC(=O)c1ccc([N+](=O)[O-])cc1", "from_step": 1}]
    assert r.starting_materials == ["O=C(O)c1ccc([N+](=O)[O-])cc1", "CCO"]
    assert r.steps[0].est_yield == 90 and r.steps[0].std_yield == 5
    assert round(r.overall_yield, 1) == 76.5  # 90% x 85%
    assert r.average_confidence == 9.5 and r.average_scalability == 8.2


def test_reaction_names_are_readable():
    assert explain.readable_rxn("Nitrotoamino") == "Nitro to amine reduction"
    assert explain.readable_rxn("O-Bndeprotection").startswith("O-Benzyl deprotection")
    assert explain.readable_rxn("Williamsonethersynthesis") == "Williamson ether synthesis"
    assert explain.readable_rxn("Fischeresterification") == "Fischer esterification"
    assert explain.readable_rxn("Reductiveamination") == "Reductive amination"
    assert explain.readable_rxn("O-TBSprotection").startswith("O-TBS protection")
    assert explain.readable_rxn("N-PMBdeprotection") == "N-PMB deprotection"
    assert explain.readable_rxn("Carboxylicacid+aminecoupling") == "Carboxylic acid + amine coupling"
    assert explain.readable_rxn(None) == explain.readable_rxn("None") == "Reaction type not given"
    assert explain.readable_rxn("Suzukicoupling") == "Suzuki coupling"


def test_reagent_names_from_smiles():
    assert explain.name_of("CO") == "methanol"
    assert explain.name_of("OC") == "methanol"            # matched after canonicalising
    assert explain.name_of("O=[Pt]=O").startswith("platinum(IV) oxide")
    assert explain.name_of("[Pd]").startswith("palladium")
    assert explain.name_of("O.O") == "water"
    assert explain.name_of("CN(C)C=O.ClCCl") == "DMF / dichloromethane"
    assert explain.name_of("CCCCCCCCCCCCCCCCCC") == ""
    lab = explain.chem_label("CCCCCCCCCCCCCCCCCC")
    assert lab["name"] == "" and lab["formula"] == "C18H38"


def test_hydrogenation_is_flagged_not_hidden():
    r = explain.build_route(HYDROGENATION_ROUTE, 0, True)
    assert r.steps[0].flags == []
    codes = [f["code"] for f in r.steps[1].flags]
    assert codes == ["hydrogenation"] and r.flagged_steps == [2]


def test_transfer_hydrogenation_and_couplings_not_flagged():
    flags = explain.step_flags("Nitrotoamino", ["[Pd]", "O=C[O-].[NH4+]"], ["CO"], "Nc1ccccc1", ["O=[N+]([O-])c1ccccc1"])
    assert flags == []
    flags = explain.step_flags("Suzukicoupling", ["CC(=O)O[Pd]OC(C)=O"], ["C1COCCO1"], "c1ccc(-c2ccccc2)cc1",
                               ["Brc1ccccc1", "OB(O)c1ccccc1"])
    assert flags == []
    flags = explain.step_flags("Nitrotoamino", ["Cl[Sn]Cl"], ["CCO"], "Nc1ccccc1", ["O=[N+]([O-])c1ccccc1"])
    assert flags == []
    assert [f["code"] for f in explain.step_flags("Alkene reduction", ["[H][H]"], [], "CC", ["C=C"])] == ["hydrogenation"]


def test_hazard_detection():
    def codes(smi):
        return {c for c, _ in explain.hazards_of(smi)}
    assert codes("CCCC[Li]") == {"pyrophoric"}
    assert codes("[Li+].[AlH4-]") == {"pyrophoric"}
    assert codes("C[Al](C)C") == {"pyrophoric"}
    assert codes("[N-]=[N+]=[N-].[Na+]") == {"explosive"}
    assert codes("Cc1c([N+](=O)[O-])cc([N+](=O)[O-])cc1[N+](=O)[O-]") == {"explosive"}  # TNT
    assert codes("O=C(Cl)Cl") == {"lethal_gas"}
    assert codes("[K+].[C-]#N") == {"lethal_gas"}
    assert codes("CC(C)(C)OOC(C)(C)C") == {"explosive"}
    for safe in ("OO", "O=C(OO)c1cccc(Cl)c1", "CC(=O)OC(C)=O", "O=[N+]([O-])c1ccccc1", "C1CCOC1", "Cl[Sn]Cl",
                 "C[Mg]Br", "CC#N", "N#Cc1ccccc1"):
        assert codes(safe) == set(), safe


def test_parse_result_puts_best_first_and_counts_flags():
    data = result(PLAIN_ROUTE, HYDROGENATION_ROUTE, LITHIUM_ROUTE, best=1)
    out = explain.parse_result(json.dumps(data))
    assert [r.number for r in out["routes"]] == [2, 1, 3]
    assert out["best"].is_best and out["best"].number == 2
    assert out["total"] == 3 and out["flagged_routes"] == 2
    plain = next(r for r in out["routes"] if r.number == 1)
    assert plain.flags == [] and plain.no_reference_count == 1
    assert plain.steps[0].reaction == "Reaction type not given"
    lith = next(r for r in out["routes"] if r.number == 3)
    assert lith.steps[0].flags[0]["code"] == "pyrophoric"


def test_parse_result_accepts_whole_job_answer_and_bad_input():
    whole = {"status": "success", "result": result(PLAIN_ROUTE)}
    assert explain.parse_result(whole)["total"] == 1
    assert explain.parse_result(result(PLAIN_ROUTE, best=7))["best"].number == 1  # bad index -> first route
    for bad in (None, "", "not json", "[]", {"routes": []}, {"path_dicts": "x"}, result()):
        out = explain.parse_result(bad)
        assert out["routes"] == [] and out["best"] is None


def test_odd_nodes_do_not_crash():
    tree = node("CCO", [node("CC=O", [leaf("CC=O")]), "junk", leaf("")],
                {"rxn_type": "Reduction", "est_yield": "n/a", "top_reagent": "notalist"})
    r = explain.build_route(tree, 0, True)
    assert len(r.steps) == 2
    assert r.steps[0].has_reference is False and r.steps[0].reaction == "Reaction type not given"
    assert r.steps[1].est_yield is None and r.steps[1].reagents == [] and r.overall_yield is None
