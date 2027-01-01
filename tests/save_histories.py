"""Save one run of each ending, for the replay test: python -m pytest tests/save_histories.py

Only when `workflows.py` gets a new shape, and after the runs of the last one are over in every
environment. Until then the saved ones stay, and the new ones go next to them.
"""

from salesforce_fde.temporal.workflows import Approval  # noqa: F401

from .test_engines import HERE, _history, base, on_temporal  # noqa: F401


def test_save(on_temporal):  # noqa: F811
    world = on_temporal
    for name in ("waiting", "applied", "rejected", "expired", "failed"):
        proposal = world.propose()
        world.start(proposal, seconds=1 if name == "expired" else 3600)
        if name == "failed":
            world.org.update("Opportunity", proposal["opportunity_id"], {"Amount": 7})
        if name in ("applied", "rejected", "failed"):
            world.click(proposal, "rejected" if name == "rejected" else "approved")
        if name != "waiting":
            assert world.end(proposal) == (name, name)
        if name == "applied":
            world.org.update("Opportunity", proposal["opportunity_id"], {"Amount": 84000})
        saved = _history(world, proposal["id"]).to_json()
        (HERE / "histories" / f"approval-{name}.json").write_text(saved + "\n")
