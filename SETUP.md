# Instalar e usar o Codex CLI deste fork

Este fork é baseado no Codex CLI 0.175.0.

## O que muda em relação ao Codex oficial

| Comando | Comportamento neste fork |
| --- | --- |
| `codex resume` | Mostra no seletor visual as sessões locais de todas as contas que usam o mesmo `CODEX_HOME`. Use `--all` para incluir outros diretórios. |
| `codex resume --last` | Retoma a sessão local mais recente da pasta, inclusive se ela foi criada com outra conta. |
| `codex resume <id>` | Abre a conversa pelo ID. Com a seleção de contas habilitada, usa a conta vinculada enquanto ela tiver cota confirmada. Caso contrário, escolhe a conta elegível com mais cota. A mesma regra vale para o seletor visual e para `--last`. |
| `codex` | Com a seleção habilitada, inicia a sessão na conta disponível com a maior porcentagem livre na janela de uso mais restritiva. Em caso de empate, prefere a conta com menos sessões abertas. |
| `codex exec` | Aplica a mesma seleção ao executar uma tarefa local. `exec resume` prefere a conta vinculada se ela tiver cota confirmada. Em `--json`, a seleção é informada em stderr e os eventos saem em stdout. |
| `codex account pessoal` | Inicia uma sessão interativa com a conta indicada. O apelido precisa estar habilitado para a pasta. |

O apelido aparece na barra de status e a conta fica vinculada à sessão enquanto ela está em uso. A seleção de contas é opcional. Sem `[account_routing]`, o CLI usa o login padrão e o seletor continua mostrando o histórico local de todas as contas.

`codex --cloud`, `codex resume --cloud` e `codex exec --cloud` usam a autenticação e os ambientes do Codex Cloud. A seleção por cota dos perfis do fork vale para sessões locais.

Se uma sessão interativa com seleção automática parar por limite de uso, falta de créditos ou rejeição do login, o CLI pode reabrir a conversa pelo mesmo ID e pedir ao agente que continue a tarefa. Ele só tenta contas habilitadas para a pasta com cota confirmada e prefere outro modelo do catálogo da conta de destino. O comando `codex account <apelido>` mantém a conta escolhida explicitamente. Se houver texto ou imagens pendentes no compositor, o CLI deixa a sessão aberta para preservar esse conteúdo.

## Instalação no Linux x86-64

Você vai precisar de Git, Docker, GitHub CLI autenticado, Python 3.11 ou superior e `bwrap` no `PATH`. Execute os blocos no mesmo terminal Bash e pare se um comando falhar.

```bash
version=0.175.0
git clone --branch caio/main https://github.com/caio-pellegrini/codex.git codex-caio
cd codex-caio
src="$PWD"
setup_dir="$(mktemp -d)"
mkdir -p "$setup_dir/build"

docker run --rm \
  -v "$src:/src" \
  -v "$setup_dir/build:/src/.local-build" \
  -v codex-resume-cargo-cache:/usr/local/cargo/registry \
  -v codex-resume-git-cache:/usr/local/cargo/git \
  -e RUSTUP_TOOLCHAIN=1.99.1 -e CARGO_INCREMENTAL=0 \
  rust:1.99.1-slim-bookworm bash /src/scripts/build-account-routing-linux.sh
```

Use os arquivos auxiliares da mesma release oficial. Se o diretório da versão já existir, use-o. Caso contrário, baixe o pacote standalone da tag indicada.

```bash
official="$HOME/.codex/packages/standalone/releases/${version}-x86_64-unknown-linux-musl"
if [ ! -x "$official/bin/codex" ]; then
  asset=codex-package-x86_64-unknown-linux-musl.tar.gz
  gh release download "rust-v$version" --repo openai/codex --pattern "$asset" --dir "$setup_dir"
  official="$setup_dir/official"
  mkdir -p "$official"
  tar -xzf "$setup_dir/$asset" -C "$official"
fi
test "$("$official/bin/codex" --version)" = "codex-cli $version"

revision="$(git rev-parse --short HEAD)"
package="$HOME/.local/lib/codex-resume-all-accounts/${version}-routing-${revision}"
if [ ! -e "$package" ]; then
  install -D -m 755 "$src/codex-rs/target/dev-small/codex" "$package/bin/codex"
  cp -a "$official/bin/codex-code-mode-host" "$official/bin/codex-exec-server" "$package/bin/"
  cp -a "$official/codex-path" "$official/codex-resources" "$package/"
  sed 's/"x86_64-unknown-linux-musl"/"x86_64-unknown-linux-gnu"/g' \
    "$official/codex-package.json" > "$package/codex-package.json"
fi
"$package/bin/codex" --version
python3 "$src/scripts/test-account-routing.py" "$package/bin/codex"
```

A última linha testa o binário em um diretório temporário, com contas fictícias. Para testar também a migração de um histórico local, acrescente `--previous-binary /caminho/do/codex-anterior`.

Para usar o fork com o comando `codex`, coloque `~/.local/bin` antes da instalação anterior no `PATH`. Guarde o destino do link atual, se houver, para poder voltar à versão anterior.

```bash
type -a codex || true
mkdir -p "$HOME/.local/bin"
codex_link="$HOME/.local/bin/codex"
if [ -e "$codex_link" ] && [ ! -L "$codex_link" ]; then
  printf '%s\n' "Preserve o executável existente em $codex_link antes de ativar."
else
  if [ -L "$codex_link" ]; then
    readlink "$codex_link"
  fi
  switch_dir="$(mktemp -d "$HOME/.local/bin/.codex-switch.XXXXXX")"
  ln -s "$package/bin/codex" "$switch_dir/codex"
  mv -T "$switch_dir/codex" "$codex_link"
  rmdir "$switch_dir"
  hash -r
  command -v codex
  codex --version
fi
```

Para voltar à instalação anterior, restaure o link que você guardou. Se você criou o link do zero, remova-o para voltar ao executável anterior no `PATH`.

## Conectar e habilitar contas

Abra um login por vez e escolha o e-mail e o workspace desejados. Os apelidos aceitam até 48 caracteres, usando letras minúsculas de `a` a `z`, dígitos e hífens. Use `--device-auth` para entrar com um código.

```bash
codex accounts login consultoria
codex accounts login pessoal --device-auth
codex accounts list
```

A lista consulta todos os perfis salvos e mostra a cota disponível, o limite atingido ou a necessidade de login. Se o servidor responder com 401 na consulta de cota, o CLI tenta renovar a credencial do perfil e consulta a cota novamente. Se a renovação falhar, a lista distingue uma indisponibilidade temporária de um login que precisa ser renovado.

Em caso de rejeição persistente na consulta de cota, `${CODEX_HOME:-$HOME/.codex}/account-routing/auth-diagnostics.jsonl` registra o apelido, o horário, o código da falha, o resultado da renovação e o ID da requisição quando disponível. O arquivo usa permissões de leitura e escrita restritas ao usuário no Linux.

Em `${CODEX_HOME:-$HOME/.codex}/config.toml`, acrescente os apelidos ao bloco `[account_routing]`. O recurso usa credenciais em arquivo, configuradas por `cli_auth_credentials_store = "file"` no nível raiz do TOML. Esse já é o padrão.

```toml
[account_routing]
accounts = ["consultoria", "pessoal"]

[account_routing.folders]
"~/projetos/consultoria" = ["consultoria"]
```

O bloco por pasta é opcional. A regra da pasta mais específica substitui a lista geral. Use caminhos absolutos ou iniciados por `~/`. Configuração, skills e histórico ficam no mesmo `CODEX_HOME`. Os logins ficam separados em `account-routing/profiles/` dentro dele.

Para renovar um login, feche as sessões que usam esse apelido e repita `codex accounts login pessoal`. Para desconectar o perfil, use `codex accounts logout pessoal` e retire o apelido das listas no TOML. Os comandos `codex login` e `codex logout` continuam gerenciando o login padrão.
