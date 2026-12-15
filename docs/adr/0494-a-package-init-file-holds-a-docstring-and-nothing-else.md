# ADR-0494: A package init file holds a docstring and nothing else

- **Date:** 2026-12-15
- **Status:** Accepted
- **Context:** Several packages re-exported names, or built a registry, in
  `__init__.py`. Python runs a package's init before any module in it, so an
  import of one small module loaded the whole package and everything that
  imports: one tool module loaded 160 `jasper` modules (73 without the init
  code), one control handler 219 (40 without). The same init files hid import
  edges between packages, and made patch targets unclear (a name patched on
  the package object is not the name the caller reads). ADR-0489 moves files
  between packages; a file that moves into a package with a loaded init
  changes what every importer of that file loads.
- **Decision:** A package's `__init__.py` holds a docstring and nothing else:
  no import, no re-export, no `__all__`, no registry, no function. A caller
  imports a name from the module that defines it. A registry is a module in
  its package, named by what it holds (`registry.py`). Exceptions, by name:
  `jasper/cli/doctor/` (its init is the `jasper-doctor` entry point, and
  ADR-0233 owns that package's import budget); vendored code under
  `jasper/turntable/vendor/`; and the tuning engine (`jasper/active_speaker/`,
  `jasper/audio_measurement/`, `jasper/sound/`, `jasper/cli/round_views/`)
  until its own cleanup. A new exception needs an ADR. Amends ADR-0489.
- **Consequences:** An import of one module loads that module and its own
  imports, not its siblings. A patch target names one object. Import lines
  get longer (`from jasper.tools.registry import ...`). No import contract
  proves the rule; a reviewer checks it when a package is added or receives a
  file. Rejected: lazy `__getattr__` re-exports in the init, which keep two
  names for one thing and hide the edge from the import graph.
