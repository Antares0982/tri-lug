{ pkgs, antares-bot }:
let
  # Use the same build tooling as the framework's overlay.
  inherit (antares-bot.inputs) pyproject-nix pyproject-build-systems uv2nix;
  workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };
  pythonBase = pkgs.callPackage pyproject-nix.build.packages { python = pkgs.python314; };
  pythonSet = pythonBase.overrideScope (
    pkgs.lib.composeManyExtensions [
      pyproject-build-systems.overlays.wheel
      antares-bot.overlays.uv2nix
      (workspace.mkPyprojectOverlay { sourcePreference = "wheel"; })
    ]
  );
  dependencies = workspace.deps.all // {
    antares-bot = [
      "pika"
      "webhooks"
    ];
  };
  venv = (pythonSet.mkVirtualEnv "tri-lug-env" dependencies).overrideAttrs (old: {
    # Check the combined lockfiles with pip since uv skips symlinked dist-info.
    postInstall = (old.postInstall or "") + ''
      ${pkgs.python314Packages.pip}/bin/pip --no-cache-dir --python "$out/bin/python3" check
    '';
  });
in
pkgs.mkShell {
  packages = [
    venv
    pkgs.uv
    # Animated sticker and GIF conversion in modules/tri_lug_utils/media.py.
    pkgs.ffmpeg
    pkgs.lottieconverter
  ];
  # Keep uv run on the combined environment, including the framework overlay.
  UV_PROJECT_ENVIRONMENT = "${venv}";
  UV_NO_SYNC = "1";
  UV_PYTHON = "${venv}/bin/python3";
  UV_PYTHON_DOWNLOADS = "never";
  shellHook = ''
    unset PYTHONPATH
    ${pkgs.nix}/bin/nix-store --add-root .nix-pyenv --realise ${venv} >/dev/null
  '';
}
