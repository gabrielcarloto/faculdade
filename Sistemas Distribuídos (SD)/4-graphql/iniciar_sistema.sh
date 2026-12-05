#!/bin/sh

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SHELL="${SHELL:-/bin/sh}"

cd "$SCRIPT_DIR" || exit 1

python3 -m gerar_chaves || exit 1

abrir_aba() {
  ghostty +new-tab \
    --working-directory="$SCRIPT_DIR" \
    --title="$1" \
    -e "$SHELL" -i -c "$2; exec \"$SHELL\" -i"
}

abrir_aba "Principal" "python3 -m principal.main"
abrir_aba "Estoque" "python3 -m estoque.main"
abrir_aba "Mock Pagamento" "python3 -m mock_pagamento.main"
abrir_aba "Pagamento" "python3 -m pagamento.main"
abrir_aba "Entrega" "python3 -m entrega.main"
abrir_aba "Promoções" "python3 -m promocoes.main"
abrir_aba "Frontend HTTP" "python3 -m http.server 8089"
