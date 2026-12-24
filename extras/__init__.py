"""Optional P2 add-on package (Python 3.12 stdlib only).

This package lives strictly outside core `closeout/`, `ops/`, `g1/`, and
`offline/`. Core modules never import from `extras/`. All adapters are opt-in
and enforce explicit loopback-only endpoints, no redirects, no proxy usage, and
fail-closed boundaries.
"""
