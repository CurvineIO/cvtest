"""The tiny job/backend contract the executor relies on.

Keep this dumb: a spec says what to run, a result says how it ended. Retries,
resource policy and tool knowledge stay in the executor or the module, so a
second adapter (M4) only has to translate these fields.
"""

import dataclasses


@dataclasses.dataclass
class JobSpec:
    """One container invocation, independent of the container runtime."""

    image: str
    command: list
    # (host source, container target, readonly)
    mounts: list = dataclasses.field(default_factory=list)
    env: dict = dataclasses.field(default_factory=dict)
    privileged: bool = False
    fuse: bool = False
    # Docker-style limits ("8g", "4"); None leaves the runtime default.
    memory: str = None
    cpus: str = None
    timeout: int = None
    name: str = None
    workdir: str = "/workspace"


@dataclasses.dataclass
class JobResult:
    exit: int = None
    timed_out: bool = False
    oom: bool = False


class Backend:
    """Run one JobSpec; adapters override run()."""

    def run(self, spec, log_path=None):
        raise NotImplementedError
