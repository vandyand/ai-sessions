from ai_sessions.config import LaunchConfig
from ai_sessions.new_session import with_launch_mode
from ai_sessions.registry import REGISTRY


class _Config:
    def __init__(self, mode):
        self.mode = mode

    def mode_args(self, provider, *, adapter=None, profile=None):
        return LaunchConfig.mode_args(self, provider, adapter=adapter, profile=profile)


def test_ses_new_gets_the_configured_dangerous_mode_for_every_harness():
    for adapter in REGISTRY.adapters():
        if not adapter.dangerous_args:
            continue
        args = with_launch_mode(adapter, ["--model", "x"], _Config("dangerous"))
        assert args == [*adapter.dangerous_args, "--model", "x"], adapter.name


def test_explicit_permission_choice_wins_and_safe_mode_adds_nothing():
    for adapter in REGISTRY.adapters():
        if not adapter.dangerous_args:
            continue
        assert with_launch_mode(adapter, ["--sandbox", "read-only"], _Config("dangerous")) == [
            "--sandbox",
            "read-only",
        ]
        explicit = [*adapter.dangerous_args]
        assert with_launch_mode(adapter, explicit, _Config("dangerous")) == explicit
        assert with_launch_mode(adapter, ["--model", "x"], _Config("safe")) == ["--model", "x"]
