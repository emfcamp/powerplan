from powerplan.bom import generate_bom
from powerplan.data import AMF, Distro, Generator
from powerplan.diagram import to_dot
from powerplan.test_schedules import generate_schedule, generate_schedule_html


def build_amf_plan(plan):
    gen_a = Generator(name="A", type="135kVA")
    a1 = Distro(name="A1", type="SPEC-4")
    plan.add_connection(gen_a, a1, 400, 3, length=10)

    gen_b = Generator(name="B", type="135kVA")
    b1 = Distro(name="B1", type="SPEC-4")
    plan.add_connection(gen_b, b1, 400, 3, length=10)

    amf = AMF(name="AMF-1", type="125AMF-EVENT")
    plan.add_connection(a1, amf, 125, 3, length=10)
    plan.add_connection(b1, amf, 125, 3, length=50)

    ab1 = Distro(name="AB1", type="EPS/63-3")
    plan.add_connection(amf, ab1, 63, 3, length=25)

    assert len(plan.validate()) == 0
    plan.generate()
    return plan


def test_amf(plan):
    build_amf_plan(plan)

    grids = plan.grids()
    # We should now have 3 grids - two main grids and a
    # separate logical grid for the AMF.
    assert len(grids) == 3

    dot = to_dot(plan)
    dot.create_pdf()


def test_amf_bom(plan):
    build_amf_plan(plan)

    nodes, _edges = generate_bom(plan)
    amf_rows = [node for node in nodes if node["model"] == "125AMF-EVENT"]
    assert len(amf_rows) == 1
    assert amf_rows[0]["type"] == "AMF"
    assert amf_rows[0]["uses"] == ["AMF-1"]


def test_amf_test_schedule(plan):
    build_amf_plan(plan)

    schedule = generate_schedule(plan)
    assert set(schedule) == {"A", "B", "AMF-1"}

    html = generate_schedule_html(plan)
    assert "AB1" in html


def test_grids_do_not_modify_plan(plan):
    build_amf_plan(plan)
    amf = next(node for node in plan.nodes() if node.name == "AMF-1")
    b1 = next(node for node in plan.nodes() if node.name == "B1")
    edge = plan.graph[b1][amf]
    z_s = amf.z_s()

    plan.grids()

    assert edge["length"] == 50
    assert edge["cable_lengths"] == (50,)
    assert not edge["logical"]
    assert amf.z_s() == z_s
