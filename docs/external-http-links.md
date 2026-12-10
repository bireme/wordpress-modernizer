# Relatório de links externos HTTP

A [issue #29](https://github.com/bireme/wordpress-modernizer/issues/29) atende à revisão manual
de links externos pela ITI. Depois de uma execução bem-sucedida de `migrate`, `update`,
`pipeline` ou `resume`, o Modernizer inspeciona cada instalação incluída na execução, usando
apenas o banco de TESTE vinculado ao `wp-config.php` local. A leitura usa o adaptador MySQL
existente e o parser de configuração literal, sem executar PHP ou carregar o WordPress.
O Modernizer não altera automaticamente nenhum link externo por meio dessa análise e não
resolve, consulta nem verifica a disponibilidade dos endereços encontrados.

O relatório é omitido no dry-run porque o banco final da modernização pode ainda não existir.
A CLI, a saída `--json` e o evento de log `external_http_report` mostram o resultado.
`completed` com zero ocorrências significa que a leitura terminou. `skipped` indica dry-run
ou fluxo incompleto. `failed` identifica uma falha do relatório com uma categoria de erro
sem dados brutos da consulta. O arquivo só é publicado após uma leitura completa. A gravação
do relatório acontece após a validação e a persistência do fluxo principal, de modo que uma
falha da análise não interfere no status da modernização. O manifesto durável e seus
checkpoints são gravados antes da análise.

O arquivo adjacente `external-http-links-<instalação>.status.json` registra o resultado
durável da tentativa sem regravar o manifesto. Consulte o relatório apontado no estado
`completed`. O estado `running` em um processo que já terminou indica interrupção. Um
`resume` concluído com sucesso usa o diretório do novo run e refaz a leitura para o plano
original, independentemente dos relatórios do run anterior. A escrita usa temporários
privados e publicação por substituição atômica. Se uma nova tentativa no mesmo run falhar,
o status aponta a falha com caminho nulo, mesmo quando existir um relatório antigo.
O dry-run não grava artefatos de relatório.

A análise usa a lista de instalações do plano que acabou de executar. Se a issue #36 passar
a incluir instalações descobertas automaticamente ou preservadas apenas no destino, essa lista
é o ponto de integração a revisar. A leitura da topologia Multisite reaproveita o inspetor
MySQL usado pelo diagnóstico de domínios.

## O que é analisado

| Tabela lógica | Campos |
| --- | --- |
| `posts` | Título, conteúdo, resumo e conteúdo filtrado de posts, páginas, anexos, revisões e tipos personalizados |
| `options` | Valores de opções, incluindo widgets e configurações de temas e plugins guardadas nessa tabela |
| `postmeta`, `termmeta`, `commentmeta` | Valores de metadados |
| `term_taxonomy` | Descrições |
| `comments` | Conteúdo e URL declarada pelo autor |
| `links` | URL, imagem, RSS e descrição |
| `sitemeta`, `blogmeta` | Metadados da rede e dos sites, quando essas tabelas existem |

A busca encontra URLs em texto, HTML, JSON com barras escapadas e payloads de strings PHP
serializadas, sem desserializar objetos. A leitura funciona por coluna, em lotes de até 100
registros paginados pela chave primária, sem `OFFSET`. Valores acima de 64 KiB em UTF-8
são buscados individualmente. As linhas do JSON são gravadas à medida que são produzidas.
Um índice SQLite temporário privado guarda o identificador e um resumo criptográfico com
chave efêmera por URL distinta. Na memória ficam o lote, o maior campo em processamento e
as posições encontradas nesse campo.

Um hostname é interno quando coincide exatamente com algum hostname conhecido, sem distinção
de caixa e após normalização de IDN e do ponto final. O critério independe do caminho e da porta.
São considerados os domínios dos caminhos configurados, `test_url`, URLs de origem e destino
registradas na migração, o hostname do `siteurl` anterior à substituição local, `home` e
`siteurl` de TESTE e constantes de URL literais suportadas.
No Multisite, acrescentam-se os domínios da rede e de seus sites e os domínios registrados no
plano original da rede, quando disponível. Subdomínios só são internos quando aparecem nessas
fontes. A classificação atende ao relatório e não participa das substituições internas do
Modernizer.

## Localização e leitura

O JSON é gravado em
`<state_directory>/<instalação-da-execução>/runs/<run-id>/external-http-links-<instalação-analisada>.json`.
Cada instalação recebe um arquivo com permissão `0600`. O caminho e as contagens aparecem na
CLI e no log operacional.

```json
{
  "version": 2,
  "installation": "sites-bigg",
  "locations": [
    {
      "site_id": 1,
      "source": "wp_posts",
      "record_id": 145,
      "field": "post_content",
      "content_type": "page",
      "url_id": 1,
      "url": "http://catalog.example.org",
      "occurrences": 2,
      "spans": [[10, 45], [70, 105]]
    },
    {
      "site_id": 7,
      "source": "wp_7_options",
      "record_id": 823,
      "field": "option_value",
      "content_type": "options",
      "url_id": 1,
      "url": "http://catalog.example.org",
      "occurrences": 1,
      "spans": [[50, 85]]
    }
  ],
  "summary": {"unique_urls": 1, "occurrences": 3}
}
```

Use `site_id`, `source`, `record_id` e `field` para localizar o valor na cópia de TESTE.
`record_id` é a chave primária da tabela, inclusive em opções e metadados. `site_id` vale
`1` em instalação simples e fica nulo para metadados globais da rede. Informe o hostname
ao revisor junto dos intervalos `spans`. Cada par `[início, fim)` delimita a ocorrência
no texto original convertido para UTF-8, contado em caracteres Unicode a partir de zero.
Por exemplo, em Python, `valor[início:fim]` recupera a representação armazenada, inclusive
com escapes. A localização usa o valor lido durante a análise. Edições posteriores podem
deslocar os intervalos.
O mesmo `url_id` agrupa valores textuais idênticos após a interpretação dos escapes,
inclusive em registros diferentes. URLs distintas podem exibir o mesmo hostname.
O JSON inclui somente esquema, hostname e porta da URL, omitindo credenciais, caminhos,
parâmetros e fragmentos. Até um segmento curto de caminho pode conter um identificador
pessoal ou um segredo sem formato reconhecível. A publicação de caminhos exigiria uma
política explícita por domínio e rota. Nenhum valor integral de campo é exportado ou enviado ao log.

## Limites

A leitura tem escopo definido pelo esquema padrão do WordPress. Ficam de fora tabelas próprias
de plugins, dados de usuário, arquivos, GUIDs, chaves de opções e de metadados, conteúdo gerado
dinamicamente e URLs criptografadas, comprimidas, ofuscadas ou percentualmente codificadas no
esquema. A extração textual usa delimitadores comuns de HTML, JSON e texto e pode perder
construções incomuns ou confundir pontuação com parte da URL. A leitura em lotes pode refletir
edições concorrentes no banco de TESTE. Configurações dinâmicas de conexão, roteamento de rede
fora das estruturas suportadas e vínculos ambíguos com endpoints de TESTE deixam a análise
indisponível. O leitor confia no cadastro de endpoints de TESTE. Quando a resolução da
migração está disponível, ele também confere o destino e rejeita o endereço, porta e
schema registrados como origem. Em `localhost`, o transporte por socket segue o ambiente
operacional. Hostnames podem conter informações identificáveis e o relatório é destinado aos
operadores autorizados.

## Referências técnicas

A [auditoria do relatório](technical-decisions.md#relatório-de-links-externos-http) vincula estas
referências à implementação e registra a data e as versões consultadas.

- Esquema de tabelas e chaves do WordPress. [`wp_get_db_schema()`](https://developer.wordpress.org/reference/functions/wp_get_db_schema/)
- Configuração literal de URLs, prefixo e Multisite. [Handbook do WordPress](https://developer.wordpress.org/apis/wp-config-php/)
- Parsing de componentes e validação de URLs na biblioteca padrão. [`urllib.parse`](https://docs.python.org/3/library/urllib.parse.html)
- Representação textual de serialização e payloads PHP. [`serialize()`](https://www.php.net/manual/en/function.serialize.php)
- Ordenação com chave única em consultas paginadas. [MySQL `LIMIT`](https://dev.mysql.com/doc/refman/8.4/en/limit-optimization.html)
- Isolamento do perfil de login do cliente MySQL. [MySQL Option Files](https://dev.mysql.com/doc/refman/8.4/en/option-files.html)
