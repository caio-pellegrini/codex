# Codex personalizado

Este repositório mantém o CLI personalizado e os scripts de distribuição. A base da versão 0.177.4 é [rust-v0.177.4](https://github.com/openai/codex/releases/tag/rust-v0.177.4). Os pacotes usam a forma `caio-vVERSÃO-rN`, com um build para macOS ARM64 e um para Linux x86_64 GNU. PC de casa e Vivobook recebem o mesmo pacote Linux, validado nos dois sistemas.

## Instalação e atualização

Use Python 3.11 ou superior e curl. Mantenha `~/.local/bin` antes dos demais diretórios do Codex no PATH. Os pacotes ficam em `~/.local/lib/codex-caio/versions/`. Sessões, memórias, MCPs, skills, hooks e preferências continuam no CODEX_HOME dessa máquina.

Baixe `codex-update` e `SHA256SUMS` no [GitHub Releases](https://github.com/caio-pellegrini/codex/releases), confira o SHA-256 do atualizador e instale o script em `~/.local/bin/codex-update`. Use a versão da release que você baixou.

```bash
grep '  codex-update$' SHA256SUMS | shasum -a 256 --check
mkdir -p ~/.local/bin
install -m 755 codex-update ~/.local/bin/codex-update
```

No Mac, configure o atalho oficial uma vez com `codex-update original /opt/homebrew/bin/codex`. No Linux, mantenha o `codex-original` existente ou aponte para o caminho absoluto de um pacote standalone oficial. Confirme com `codex-original --version`.

```bash
codex-update stage caio-v0.177.4-r1
codex-update status
```

O comando `stage` imprime o caminho absoluto do candidato. Use esse caminho nos testes antes da troca. Com a ativação autorizada, rode `codex-update activate caio-v0.177.4-r1`. Para futuras atualizações, `codex-update update` verifica e ativa a release estável mais recente. Informe a tag para escolher uma versão. `codex-update rollback` restaura o executável anterior, mantendo o histórico e as preferências no lugar. Para evitar disputas com um daemon ou migrações concorrentes, faça a troca com as sessões locais encerradas.

## Contas e continuidade

Cadastre cada conta na própria máquina pelo login oficial do ChatGPT. As credenciais dos perfis legados continuam em `account-routing/profiles/`, respeitando o armazenamento de autenticação configurado. O exemplo abaixo acrescenta uma lista de contas ao TOML existente. A pasta mais específica define as contas permitidas para aquele projeto.

```toml
[account_routing]
accounts = ["pessoal", "trabalho"]

[account_routing.folders]
"~/projetos/trabalho" = ["trabalho"]
```

```bash
codex accounts login pessoal --device-auth
codex accounts list
codex --account pessoal login status
codex account pessoal
codex --account pessoal resume
codex --account pessoal resume ID_DA_SESSAO
codex --account pessoal exec resume --last "Continue a tarefa"
```

O seletor de `codex resume`, o `/resume` e a busca com `--last` mostram as sessões locais de todas as contas. Ao retomar uma sessão, o Codex prefere a conta que a criou quando ela ainda tem cota; caso contrário, escolhe a conta elegível com mais cota, sem pedir novo login. Se uma conta atingir o limite de uso ou perder o login durante a sessão, o Codex retoma a mesma conversa com a próxima conta elegível. O apelido da conta em uso aparece na barra de status. `codex accounts logout pessoal` desconecta só o perfil informado. O login padrão continua disponível pelos comandos oficiais.

## Compilação e publicação

Verifique espaço e memória antes de começar. Instale o Rust indicado por `codex-rs/rust-toolchain.toml`, Python 3.11+, Git e curl. No Mac, use Xcode. No Linux x86_64, use as ferramentas de compilação, clang, lld, cmake, pkg-config, libcap-dev, libasound2-dev e libssl-dev. Um ambiente Linux GNU com glibc mais antiga que a das máquinas de destino facilita a reutilização. Verifique as dependências do binário com `ldd` e execute o pacote em cada destino.

```bash
scripts/caio/build /caminho/absoluto/de/build
python3 scripts/caio/test-distribution.py
python3 scripts/caio/test-candidate.py /caminho/do/candidato/bin/codex
```

No Mac, defina `CODEX_CODESIGN_IDENTITY` com o nome ou o SHA-1 de um certificado local de assinatura de código (por exemplo, `Codex Caio Local Signing`, nas Chaves de login). O build assina o executável com o identificador fixo `com.caio.codex`. Com a mesma identidade em todos os builds, a autorização "Permitir Sempre" das Chaves continua valendo após atualizações e rollbacks. Sem a variável, o binário fica com assinatura ad-hoc e o macOS volta a pedir a senha a cada build novo.

O script de build usa o commit local, verifica os SHA-256 do V8 e monta uma árvore de compilação separada para os ajustes do Cargo exigidos pela tag. Para testar migração, rode o teste com `--previous-binary` apontando para o 0.175.0 personalizado. Use `--rtk` para exercitar o hook nativo com um comando sintético. Verifique também a configuração local com `rtk init --show --codex`. Se a versão instalada só oferecer instruções, valide uma versão do RTK com `rtk hook codex` em ambiente isolado antes de configurar o hook da máquina.

Empacote o binário em cada arquitetura usando os recursos da mesma release oficial. O script confere o SHA-256 do pacote upstream e imprime a linha de checksum do novo arquivo. Use um diretório de saída vazio.

```bash
tag=caio-v0.177.4-r1
commit=$(git rev-parse HEAD)
scripts/caio/package "$tag" aarch64-apple-darwin /caminho/do/binario-mac "$commit" /caminho/dos/artefatos
scripts/caio/package "$tag" x86_64-unknown-linux-gnu /caminho/do/binario-linux "$commit" /caminho/dos/artefatos-linux
```

Valide os dois pacotes no Mac e nos dois Ubuntu antes de publicar. Reúna os dois arquivos `.tar.gz` e uma cópia de `scripts/caio/codex-update` no diretório de release. Gere `SHA256SUMS` com `shasum -a 256 codex-*.tar.gz codex-update > SHA256SUMS`. Anexe os quatro arquivos ao GitHub Releases, com a tag apontando para o commit efetivamente testado. Mantenha os artefatos fora do Git.

O workflow `Caio native builds` usa runners padrão do GitHub nos dois sistemas. Ele roda quando uma branch `caio/upgrade-*` recebe mudanças no código ou no processo de build e também aceita execução manual. Ele compila, testa e prepara os pacotes com permissões de leitura. A validação nas três máquinas e a publicação ficam sob controle do mantenedor.

A manutenção migrou para este repositório. Os patches 0.172.0 do repositório anterior ficam como referência histórica para arquivamento após a conclusão da migração.
