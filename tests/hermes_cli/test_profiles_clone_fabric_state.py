"""``--clone-all`` leaves out the record of where the source profile's chats ran on pool computers."""
from hermes_cli.profiles import _clone_all_copytree_ignore


def test_a_cloned_profile_does_not_get_the_sources_placement_records(tmp_path):
    """They name sessions the clone does not have (its ``state.db`` is not copied either), and a damaged one made
    the clone's gateway refuse the first message after every start."""
    names = ["fabric-placed.json", "fabric-placed.json.damaged", "fabric-left-silent.json", "config.yaml"]
    for name in names:
        (tmp_path / name).write_text("{}", encoding="utf-8")
    assert set(names) - _clone_all_copytree_ignore(tmp_path)(str(tmp_path), names) == {"config.yaml"}
