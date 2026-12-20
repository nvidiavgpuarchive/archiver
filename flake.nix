{
  description = "archiver: dev shell with everything uv doesn't manage";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      devShells = forAllSystems (
        pkgs:
        let
          inherit (pkgs) lib stdenv;

          # `7z` for zip_crc_ok. Current 7-Zip only ships `7zz`, so add the name
          # the code looks for.
          sevenZip = pkgs.runCommand "7z-${pkgs._7zz.version}" { } ''
            mkdir -p $out/bin
            ln -s ${pkgs._7zz}/bin/7zz $out/bin/7zz
            ln -s ${pkgs._7zz}/bin/7zz $out/bin/7z
          '';

          # Libraries that prebuilt Linux binaries need, loaded through nix-ld:
          # uv's standalone Python and its manylinux wheels (greenlet and
          # frozenlist need libstdc++), and the Chromium builds that
          # `uv run playwright install chromium` downloads (chromium and
          # chromium-headless-shell).
          nixLdLibraries = with pkgs; [
            stdenv.cc.cc.lib # libstdc++, libgcc_s
            zlib
            # Chromium
            glib
            nss
            nspr
            dbus
            expat
            libgbm
            libdrm
            libxkbcommon
            libx11
            libxcomposite
            libxdamage
            libxext
            libxfixes
            libxrandr
            libxcb
            at-spi2-core # libatk, libatk-bridge, libatspi
            systemdMinimal # libudev
            alsa-lib
            cups
            cairo
            pango
            fontconfig
            freetype
          ];
        in
        {
          default = pkgs.mkShellNoCC (
            {
              packages = [
                pkgs.uv
                sevenZip
                pkgs.git
                pkgs.cacert
              ];

              # Let uv install and use its own Python 3.12 (see .python-version)
              # rather than a Nix one: Nix's Python can't load manylinux wheels
              # that link libstdc++ (greenlet, needed by Playwright) without a
              # shell-wide LD_LIBRARY_PATH, while uv's Python runs through
              # nix-ld and finds them in NIX_LD_LIBRARY_PATH below.
              UV_PYTHON_PREFERENCE = "only-managed";

              shellHook = ''
                # uv's Python looks for /etc/ssl/cert.pem, which NixOS lacks.
                # Exported here because `nix develop` drops an SSL_CERT_FILE
                # attribute and keeps the caller's value (usually unset).
                export SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt
                if [ ! -d .venv ]; then
                  echo "archiver: run 'uv sync' to create .venv" >&2
                fi
              '';
            }
            // lib.optionalAttrs stdenv.hostPlatform.isLinux {
              # nix-ld (programs.nix-ld.enable on NixOS) runs prebuilt binaries
              # with these libraries; use this nixpkgs' loader so its glibc
              # matches the libraries.
              NIX_LD = stdenv.cc.bintools.dynamicLinker;
              NIX_LD_LIBRARY_PATH = lib.makeLibraryPath nixLdLibraries;
              # Playwright's host check looks for Debian/Ubuntu packages.
              PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "1";
            }
          );
        }
      );
    };
}
