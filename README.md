# Spotify Backup

![GitHub Workflow Status](https://github.com/bkmoises/spotify-backup/actions/workflows/main.yml/badge.svg)

Backup das playlists e das **Músicas Curtidas** do usuário autenticado no Spotify, armazenado em um Gist do GitHub. A execução automática ocorre diariamente às **03:00 UTC**, com opção manual em **Actions > Spotify Playlist Backup > Run workflow**.

## Arquivos e funcionamento

- `spotify_backup_gist.py`: autenticação, coleta, validação e publicação.
- `requirements.txt`: dependências Python.
- `tests/test_spotify_backup.py`: testes com HTTP simulado, sem acesso a contas reais.
- `.github/workflows/main.yml`: backup agendado/manual, após executar os testes.
- `.github/workflows/tests.yml`: testes em pushes e pull requests, sem secrets.

O Gist recebe o backup das playlists e, quando autorizado, o das Músicas Curtidas na mesma requisição:

- `spotify-backup.json`: lista de playlists, mantendo os campos `id`, `name` e `tracks` do formato anterior.
- `spotify-liked-songs.json`: lista de Músicas Curtidas, antes não coletadas pelo script.

As faixas mantêm `track_id`, `artist` e `name`, com metadados adicionais de artistas, URI, tipo, arquivo local e data de inclusão quando disponíveis. Itens indisponíveis são preservados na posição original com `unavailable: true`; arquivos locais e episódios não são descartados. Este é um backup de metadados, sem download de áudio, álbuns salvos ou artistas seguidos.

## Proteção do backup anterior

O script coleta todas as páginas das coleções que vai atualizar antes de publicar. Cada resposta precisa ter status HTTP de sucesso e estrutura válida. Os totais devem coincidir com o número de itens recebidos; mudanças de total e de `snapshot_id` da playlist durante a coleta cancelam a execução.

Erros HTTP, timeout, JSON inválido, paginação incompleta ou repetida e falhas na leitura do backup anterior interrompem a execução **antes da atualização do Gist**. Há até três novas tentativas para leituras e renovação do token em falhas transitórias, incluindo HTTP 429 com `Retry-After`. A gravação não é repetida automaticamente.

Antes da atualização, o backup existente é lido e comparado, incluindo conteúdo completo de arquivos que o GitHub retorne truncados. A gravação é bloqueada quando:

- nenhuma faixa é coletada em toda a biblioteca;
- uma coleção anteriormente preenchida retorna completamente vazia;
- uma playlist presente nos dois backups passa de preenchida para vazia;
- uma playlist do backup anterior some e o Spotify informa que o token tem permissões limitadas para playlists.

Playlists novas vazias são permitidas se houver músicas em outra coleção. Remoções parciais de faixas e exclusões individuais de playlists continuam refletindo o estado atual do Spotify. Essa proteção não detecta toda resposta semanticamente incorreta da API nem oferece uma transação única entre Spotify e GitHub. As execuções deste workflow são serializadas para evitar gravações concorrentes.

## Configuração

1. Crie um Gist **secret** e anote seu ID. Para iniciar, use um arquivo de apresentação, como `README.txt`; os JSONs serão criados pelo script. Um Gist secret é acessível por quem possui o link.
2. Cadastre um aplicativo no [Spotify Developer Dashboard](https://developer.spotify.com/dashboard/).
3. Autorize a conta e gere um refresh token com `playlist-read-private` e `playlist-read-collaborative` para a cobertura de playlists. Inclua `user-library-read` para atualizar as Músicas Curtidas. Se o Spotify informar que o token não tem esse último escopo, o script registra um aviso, atualiza as playlists se a coleta for válida e preserva qualquer arquivo de curtidas existente. Para acrescentar permissões, autorize o aplicativo novamente e atualize o secret `REFRESH_TOKEN`.
4. Em **Settings > Secrets and variables > Actions**, configure:

| Secret | Conteúdo |
| --- | --- |
| `CLIENT_ID` | Identificador do aplicativo Spotify |
| `CLIENT_SECRET` | Segredo do aplicativo Spotify |
| `REFRESH_TOKEN` | Refresh token da conta autorizada |
| `USER_ID` | ID da mesma conta; o script valida a identidade |
| `GIST_ID` | ID do Gist de destino |
| `GIST_TOKEN` | Token GitHub com permissão de escrita em Gists |

O script usa os endpoints atuais de [playlists do usuário](https://developer.spotify.com/personal/documentation/web-api/reference/get-a-list-of-current-users-playlists), [itens da playlist](https://developer.spotify.com/personal/documentation/web-api/reference/get-playlists-items) e [Músicas Curtidas](https://developer.spotify.com/personal/documentation/web-api/reference/get-users-saved-tracks). A cobertura depende das permissões concedidas e do acesso disponibilizado pelo Spotify ao aplicativo. Se uma playlist listada não puder ser lida, a execução falha e preserva o backup anterior.

## Desenvolvimento e testes

O workflow usa Python 3.12. Para executar localmente:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile spotify_backup_gist.py
```

Para um backup real, configure as seis variáveis acima no ambiente ou em um `.env` local e execute:

```bash
python spotify_backup_gist.py
```

Esse comando **atualiza o Gist configurado**; use um Gist de teste durante o desenvolvimento. Nunca versione tokens, `.env` ou dados pessoais. A execução retorna código 1 em falhas e evita registrar tokens e corpos de respostas.

## Falhas e recuperação

Consulte os logs em **Actions**. Em falhas de leitura, corrija permissões, credenciais ou disponibilidade da API e execute novamente. Se a conexão cair durante o PATCH, confira o histórico do Gist: o servidor pode ter aplicado a atualização antes da perda da resposta.

Para recuperar um backup já sobrescrito pelo script antigo, abra o Gist, entre em **Revisions** e recupere o conteúdo da última revisão válida. Se o arquivo atual estiver vazio ou inválido, restaure essa revisão antes de executar a nova versão.

Se uma coleção foi esvaziada intencionalmente, confirme a alteração no Spotify, guarde a revisão anterior e ajuste manualmente apenas a coleção correspondente no JSON do Gist para `[]` antes de executar novamente. Uma biblioteca totalmente sem faixas permanece bloqueada por segurança.
