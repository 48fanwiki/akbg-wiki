# Build/run environment for the AKBGwiki MkDocs site.
#
# Usage:
#   nix-shell shell.nix            # enter the shell
#   nix-shell shell.nix --run "uv sync"
#   nix-shell shell.nix --run "mkdocs serve -a 127.0.0.1:8000"
#
# Python deps (mkdocs, mkdocs-material) are managed by uv via pyproject.toml;
# uv downloads its own CPython, so no interpreter is needed from nix.
# pagefind (search index) is used by hooks/build_hooks.py.
{ pkgs ? import <nixpkgs> { } }:

pkgs.mkShell {
  packages = with pkgs; [
    uv
    pagefind
  ];

  shellHook = ''
    echo "AKBGwiki dev shell: uv $(uv --version | head -1), pagefind $(pagefind --version 2>/dev/null || echo n/a)"
    if [ ! -d .venv ]; then
      echo "Tip: run 'uv sync' to create the virtualenv and install deps."
    fi
  '';
}