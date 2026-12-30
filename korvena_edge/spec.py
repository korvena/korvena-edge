"""device.json format versions, so a file written today still loads years from now.

- "spec_version" (an integer) says which format a device.json uses. A file without one is version 1.
- Older files are upgraded in memory on load by the steps in MIGRATIONS, one version at a time,
  and `korvena_edge upgrade-spec` writes the upgraded file (keeping a .bak copy).
- A file newer than this runtime understands is refused: an old runtime must never quietly
  ignore a safety field it does not know. Update the runtime instead.

To change the format: bump CURRENT and add MIGRATIONS[CURRENT - 1], a function that takes a
version CURRENT - 1 spec and returns it in the new format. Never edit an existing step.
"""
import copy

CURRENT = 1
MIGRATIONS = {}  # version n -> function(spec) returning the spec in version n + 1


class SpecVersionError(ValueError):
    pass


def version_of(spec):
    v = spec.get("spec_version", 1)
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise SpecVersionError("spec_version must be a whole number, 1 or higher")
    return v


def upgrade(spec, migrations=None, current=None):
    """Return (spec in the current format, list of versions it passed through). The input is not changed."""
    migrations = MIGRATIONS if migrations is None else migrations
    current = CURRENT if current is None else current
    v = version_of(spec)
    if v > current:
        raise SpecVersionError(f"this device.json uses format {v}, but this Korvena Edge reads up to format {current}: "
                               "update the runtime")
    out, steps = copy.deepcopy(spec), []
    while v < current:
        step = migrations.get(v)
        if step is None:
            raise SpecVersionError(f"no upgrade from device.json format {v}")
        out = step(out)
        v += 1
        out["spec_version"] = v
        steps.append(v)
    out["spec_version"] = current
    return out, steps


def stamp(spec):
    """Mark a newly built device.json with the current format."""
    spec["spec_version"] = CURRENT
    return spec
