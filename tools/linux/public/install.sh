#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -d $1 || ! -f $1/q2prox || ! -x $1/q2prox || ! -f $1/q2pro-x.png || -z $2 ]]; then
    echo "Usage: bash $0 RUNTIME DESTDIR" >&2
    exit 1
fi
runtime=$(cd "$1" && pwd -P)
dest=$(realpath -m -- "$2")
if [[ $dest == / ]]; then
    echo "DESTDIR must not be /" >&2
    exit 1
fi
if [[ $(head -n 1 "$runtime/q2prox") != '#!/usr/bin/env python3' ]] ||
   ! python3 -c 'import ast, sys; ast.parse(open(sys.argv[1], encoding="utf-8").read())' "$runtime/q2prox"; then
    echo "Invalid q2prox launcher" >&2
    exit 1
fi
if [[ -n $(find "$runtime" \( -iname '*.pak' -o -iname 'alsoft.ini' \) -print -quit) ]]; then
    echo "Runtime must not contain PAK files or alsoft.ini" >&2
    exit 1
fi
install -d "$dest/opt/q2prox" "$dest/usr/bin" "$dest/usr/share/applications" \
    "$dest/usr/share/icons/hicolor/32x32/apps"
cp -a "$runtime/." "$dest/opt/q2prox/"
chmod -R u+rwX,go+rX,go-w "$dest/opt/q2prox"
ln -s /opt/q2prox/q2prox "$dest/usr/bin/q2prox"
install -m 644 "$runtime/q2pro-x.png" "$dest/usr/share/icons/hicolor/32x32/apps/io.github.q2trek.Q2PROX.png"
cat > "$dest/usr/share/applications/io.github.q2trek.Q2PROX.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Q2PRO-X
Exec=q2prox
Icon=io.github.q2trek.Q2PROX
Categories=Game;ActionGame;
Terminal=false
DESKTOP
chmod 644 "$dest/usr/share/applications/io.github.q2trek.Q2PROX.desktop"
