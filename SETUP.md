# Configurar o Codex no notebook

Este guia instala a versão modificada do Codex CLI e registra as contas em uma única configuração de usuário. O fluxo de build foi validado em Linux x86-64. Use Git, GitHub CLI autenticado, Docker, Python 3.11 ou superior e `bwrap` disponível no `PATH`. Em outro sistema ou arquitetura, adapte o build e verifique o candidato nessa plataforma antes de ativá-lo.

## Compilar e preparar o candidato

Use um clone deste fork com a tag `caio-v0.172.0`. Execute os comandos a partir da raiz do clone e reaproveite as variáveis nos blocos seguintes.

```bash
version=0.172.0
git switch --detach "caio-v$version"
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

O teste usa um `CODEX_HOME` temporário e um serviço simulado. Ele cobre a seleção automática, a seleção explícita, o seletor visual de sessões, a retomada com o mesmo ID e a exibição do apelido. Se uma versão candidata já estiver instalada no caminho calculado, valide aquele executável ou prepare outro diretório antes de substituí-lo.

## Conectar as contas

1. Descubra o `CODEX_HOME` que o Codex normalmente usa no notebook. Quando a variável estiver vazia, o diretório padrão é `~/.codex`. Crie o diretório se for uma primeira instalação. Preserve o `auth.json` padrão, as skills, os arquivos `AGENTS.md` e os dados de sessão existentes. O roteamento usa credenciais em arquivo, que é o padrão. Se houver uma exigência de armazenamento gerenciado, confira a compatibilidade antes de habilitar a função.
2. Confirme com o responsável pela instalação o e-mail, o alias e o workspace esperado de cada perfil. Apelidos aceitam letras minúsculas ASCII, dígitos e hífens. Um apelido novo identifica um login neste computador. As assinaturas e os workspaces já existem no ChatGPT.
3. Com o executável candidato, abra um login por vez. Use o navegador no mesmo computador. Se o titular da conta precisar de outro navegador, envie a URL exata que o CLI imprimiu para aquela tentativa. Para autenticar por código, use `--device-auth` e siga o endereço e o código exibidos pelo próprio CLI.
4. Depois de cada autorização, confira o e-mail e o workspace daquele perfil local. O agente pode comparar os metadados da conta em memória e reportar somente se correspondem. Para o mesmo e-mail em dois workspaces, confira que as identidades de workspace são distintas. Se a conta estiver errada, refaça o login antes de habilitar o perfil.
5. Faça backup privado do `config.toml` existente e acrescente os apelidos verificados à lista que já existir. Preserve os demais campos. Os perfis mantêm autenticação separada, enquanto configuração, skills e histórico usam o mesmo diretório nesta máquina.

```bash
codex_home_dir="${CODEX_HOME:-$HOME/.codex}"
mkdir -p -m 700 "$codex_home_dir"
CODEX_HOME="$codex_home_dir" "$package/bin/codex" accounts login consultoria
CODEX_HOME="$codex_home_dir" "$package/bin/codex" accounts login pessoal --device-auth
CODEX_HOME="$codex_home_dir" "$package/bin/codex" accounts list
```

Exemplo da seção a acrescentar no `config.toml` compartilhado. Preencha com os apelidos cadastrados no notebook. O bloco por pasta é opcional e substitui a lista geral naquele caminho.

```toml
[account_routing]
accounts = ["consultoria", "pessoal"]

[account_routing.folders]
"~/projetos/consultoria" = ["consultoria"]
```

Para reproduzir instruções e preferências da outra máquina, use os arquivos indicados pelo responsável pela instalação e ajuste os caminhos locais de projetos e ferramentas. Refaça as autorizações do ChatGPT e dos conectores no notebook. O histórico das conversas já gravado em outra máquina é local a ela. O comando de retomada funciona no notebook para sessões existentes no histórico local e na pasta indicada pelo comando.

## Ativar, verificar e voltar atrás

Confirme que `~/.local/bin` está no `PATH`. Registre o caminho do executável anterior e guarde o backup do TOML. Se `~/.local/bin/codex` já for um arquivo regular, preserve essa instalação antes de escolher como ativar o candidato. Para um link simbólico existente ou um caminho ainda vazio, a troca abaixo é atômica e vale para as próximas execuções.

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
  codex accounts list
fi
```

Em um terminal novo, execute `codex` para verificar a seleção automática e o apelido no rodapé. Execute `codex account <apelido>` para verificar uma escolha explícita. Em uma pasta com histórico local, rode `codex resume` para ver o seletor visual ou use `codex resume <id>` para abrir diretamente. Se a conta vinculada estiver indisponível, a escolha de outra conta acontece depois da seleção da conversa.

Para voltar atrás, restaure o destino do link que você registrou e o backup do TOML. Se a instalação anterior era resolvida em outro diretório do `PATH`, retire o novo link. Abra outro terminal para verificar o executável ativo. Os perfis cadastrados continuam disponíveis para uma nova ativação.

Abra o agente neste repositório e peça **“Leia o AGENTS.md e configure o Codex deste notebook. Vou autorizar no navegador as contas que eu indicar.”**
