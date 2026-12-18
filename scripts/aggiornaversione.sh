#!/usr/bin/env bash
# Release di labirinto-ricette, lanciata a mano invece del workflow GitHub.
# Versione da custom_components/labirinto_ricette/manifest.json.
# Crea la release v<versione> se manca, con le note generate da GitHub.
# L'APK non è in questo repository: sta in hasspak.
set -euo pipefail
cd "$(dirname "$0")/.."
DRY_RUN="${DRY_RUN:-0}"
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "Ci sono modifiche non committate: committa o annulla prima della release." >&2
  exit 1
fi
git checkout -q main
git pull -q --ff-only origin main
VERSION=$(grep -oP '"version"\s*:\s*"\K[^"]+' custom_components/labirinto_ricette/manifest.json | head -1)
if [ -z "$VERSION" ]; then
  echo "Versione non trovata in custom_components/labirinto_ricette/manifest.json" >&2
  exit 1
fi
TAG="v$VERSION"
if gh release view "$TAG" >/dev/null 2>&1; then
  echo "$TAG ha già la sua release"
  exit 0
fi
echo "Creo la release $TAG"
if [ "$DRY_RUN" = 1 ]; then echo "[dry-run] gh release create $TAG --latest"; exit 0; fi
gh release create "$TAG" --target "$(git rev-parse HEAD)" --title "$TAG" --generate-notes --latest
echo "Release $TAG pubblicata."
