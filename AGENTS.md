# Instruções para configurar o Codex em outra máquina

Quando o usuário pedir para instalar ou reproduzir este setup, siga o [guia de instalação](SETUP.md) até verificar o comando global. Use a tag do fork indicada no guia para reproduzir a versão correspondente. Confira o sistema e a arquitetura antes de seguir o caminho de build.

- Preserve o executável, o `CODEX_HOME` e a autenticação da sessão que está conduzindo o trabalho. Compile em um checkout separado. Teste o candidato por caminho absoluto com o teste isolado antes de trocar o comando global.
- Use o `config.toml` de usuário do notebook como fonte comum. Preserve configurações, instruções, skills, plugins e histórico encontrados na máquina. Acrescente a seleção de contas sem substituir o TOML por uma cópia de exemplo.
- Peça ao usuário somente os e-mails, apelidos e workspaces necessários para o cadastro. Abra um login por vez, envie o link quando outro navegador for necessário e espere pela autorização. Verifique o e-mail e o workspace antes de incluir o apelido na seleção global. Para dois perfis do mesmo e-mail, compare os workspaces.
- Conclua a instalação e verifique o binário global quando houver autorização. Informe os apelidos cadastrados e qualquer login pendente. Use o guia para validar o seletor visual de sessões e a seleção de conta.
- Mantenha credenciais e dados de login locais. Use novas autorizações na outra máquina. Registre apenas exemplos genéricos e instruções neste repositório.
