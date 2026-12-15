# Achados da auditoria técnica

Auditoria de 2026-12-10 sobre `f2106dda75cf84e542ae63e8452eff27ceb8e2af`. Consulte o
[catálogo](technical-decisions.md) para decisões, evidência e referências numeradas.
As prioridades desta auditoria usam P0 para segurança ou integridade críticas, P1 para
problemas relevantes de funcionamento ou proteção, P2 para melhorias técnicas e P3 para
melhorias documentais. Prioridades atribuídas em outras issues podem seguir critérios próprios.

## Achados por prioridade

Nenhum P0 foi demonstrado nas condições inspecionadas. A revisão foi estática, com testes
locais e sem acesso operacional a instalações.

| ID | Prioridade e estado | Evidência e consequência | Acompanhamento |
| --- | --- | --- | --- |
| A-01 | P1 · Confirmado no código e relatado na #32 | W03/W04. O comando valida bootstrap reduzido, mas a sondagem pós-etapa do [runner](../src/wp_modernizer/pipeline/runner.py) inclui bootstrap completo. Uma regressão causada por plugin/tema pode bloquear antes das etapas que o atualizariam. | [#32](https://github.com/bireme/wordpress-modernizer/issues/32). Tratado: checkpoints de Core toleram `PLUGIN_OR_THEME_CONFLICT` transitório e a última etapa exige sua resolução ([operações](operations.md#saúde-após-cada-etapa)). |
| A-02 | P1 · Confirmado no código | W03/M06. O [runtime](../src/wp_modernizer/infrastructure/runtime_operations.py) chama `core update-db` sem `--network`. F08 distingue execução em toda a rede. O teste de checkpoint confirma a chamada individual e a migração de domínios não demonstra atualização de schema de todos os sites. | Validar schemas de todos os sites antes de afirmar suporte integral a atualizações Multisite. |
| A-03 | P1 · Confirmado no código e relatado na #33 | R03. O [runner](../src/wp_modernizer/pipeline/runner.py) recusa `resume` quando a impressão persistida diverge. Uma correção manual legítima que altera o fingerprint impede a retomada do mesmo fluxo. | [#33](https://github.com/bireme/wordpress-modernizer/issues/33). Reavaliar trilha de autorização, preservação de histórico e verificação posterior. |
| A-04 | P1 · Confirmado no código e relatado na #34 | A03/R02. O [runner](../src/wp_modernizer/pipeline/runner.py) grava o checkpoint antes de alterar o status por regressão. Nessa ramificação troca o status sem trocar a mensagem. Terminal, checkpoint e manifesto podem descrever resultados diferentes, inclusive sucesso como razão da falha. | [#34](https://github.com/bireme/wordpress-modernizer/issues/34). Tratado: o status final é decidido antes do checkpoint e a mensagem informa a regressão, o erro fatal e o resultado da operação. |
| A-05 | P1 · Confirmado na análise estática | S02/S06. [HTTPS](../src/wp_modernizer/application/test_https.py) e [indexação](../src/wp_modernizer/application/test_indexing.py) consultam valores da configuração de TESTE. A saída isolada de senha pode passar pelo [logger](../src/wp_modernizer/observability/logging.py) sem máscara. Manifestos e logs também podem conter snapshots com dados do site. O impacto depende de quem pode ler os artefatos. | Limite já registrado em [segurança](security.md). Rever a política de captura e controle de acesso. Nenhum valor real foi consultado. |
| A-06 | P1 · Confirmado no código e relatado na #36 | M07/R01. A lista de exclusões vem das instalações configuradas. A substituição da árvore pai pode remover uma instalação filha existente só no destino. O backup de arquivos do pai fornece caminho de restauração manual e a ferramenta não reintegra automaticamente a filha. | [#36](https://github.com/bireme/wordpress-modernizer/issues/36). Reavaliar descoberta e política explícita de preservação. |
| A-07 | P1 · Evidência operacional na #36 e escopo confirmado no código | M04/M08/S05. A cópia pode carregar regras de autenticação específicas da origem e deixar permissões incompatíveis com o serviço web. A sondagem CLI não garante acesso HTTP ao login/admin nem preservação da autenticação do destino. | #36. Verificar configurações específicas de ambiente, exposição em TESTE e permissões efetivas. |
| A-08 | P2 · Limite confirmado | W04/R02. O sucesso do [runner](../src/wp_modernizer/pipeline/runner.py) depende de status e regressão relativa. Saúde já degradada sem nova regressão pode coexistir com execução bem-sucedida, se as operações exigidas passarem. A exceção de backup sem destino usa a métrica explícita de ausência e preserva verificações posteriores. | #32/#36. Parcialmente tratado: regressões toleradas exigem resolução na última etapa; saúde já degradada antes do run e sondagens por instalação seguem em aberto. |
| A-09 | P2 · Limites confirmados | R03. O fingerprint de retomada cobre metadados, pode faltar após interrupção abrupta e é calculado para o caminho raiz da execução. Há verificações por etapa no banco, sem verificação global de integridade ou igualdade com um snapshot. | #33/#36. Rever cobertura de alterações, concorrência e critérios de retomada. |
| A-10 | P2 · Limites confirmados | M03/R01. O backup automático cobre arquivos, e o dump temporário copia o banco de origem. Recuperação integral do TESTE anterior depende de backup externo do seu banco. Não há política automática de retenção, e consistência do dump depende das condições de F21. | [#28](https://github.com/bireme/wordpress-modernizer/issues/28) para retenção. Validar integridade da restauração e capacidade de armazenamento antes de avaliar automação adicional. |
| A-11 | P2 · Versões e condições revisadas | W01/W02/T02. PHP 7.4 e 8.1 estão fora do suporte upstream (F05) e PHP 8.2 aproxima-se do EOL (F06). A matriz do Core já lista 7.2/PHP 8.6 (F04), que estão fora da política aceita como alvo/runtime final. MySQL/MariaDB podem divergir em nomes e formato de dump (F21–F22). | Revisar matriz aprovada e validações de laboratório. Compatibilidade do Core não identifica, por si só, suporte do Modernizer ou existência de backports da distribuição. |
| A-12 | P2 · Limite confirmado | H02/H03. A análise é somente leitura e usa paginação por chave. Páginas em consultas distintas podem refletir mudanças concorrentes, e campos/esquemas fora da seleção ficam sem cobertura. O relatório mostra o que foi observado, com escopo conhecido. | Reavaliar consistência e lista de instalações/topologias após #36. |
| A-13 | P2 · Limites confirmados | S03/S05/S06. Há admissão de chave nova sob `accept-new` explícito e há preservação de links absolutos no transporte por senha. Manifestos/checkpoints usam permissões herdadas do ambiente, enquanto relatório/status são publicados com `0600`. | Conferir confiança do host, isolamento da árvore, usuários autorizados e política de acesso aos artefatos. Reavaliar permissões na #36. |
| A-14 | P2 · Evidência local de dependências | A04/T03. `pip-audit` encontrou 46 registros de alertas em 5 pacotes no ambiente de desenvolvimento existente (`certifi`, `filelock`, `msgpack`, `setuptools`, `urllib3`). A instalação limpa e temporária do wheel com `pip-audit` encontrou 21 registros em `pip` 24.0 e `setuptools` 65.5.0, ferramentas fornecidas pela criação do venv. As contagens incluem entradas repetidas da base, e o próprio wheel local não foi consultável no PyPI. | Reproduzir no ambiente de CI efetivo e avaliar componentes e versões concretas. O resultado local não determina exposição do Modernizer em produção. |
| A-15 | P3 · Corrigido na documentação | A02. Os guias exigiam rota pronta inclusive para `migrate`. Desde `825a5b7`, o serviço aplica `assert_ready` a `update` e `pipeline`, enquanto `migrate` continua sujeito às capacidades e às etapas efetivas. | [Operações](operations.md#ordem-real-da-migração) e [configuração](configuration.md#runtimes-php-e-destino-wordpress) atualizadas. |
| A-16 | P3 · Evidência histórica parcial | W02/M02/R03/A04/T01/T03. O código prova a rota exata, a ordem das portas, o fingerprint, o limiar de cobertura e as ferramentas escolhidas. A evidência histórica encontrada não justifica todos os valores, critérios e escolhas de biblioteca. | Acrescentar evidência de decisão quando disponível, com casos que sustentam cada checkpoint, infraestrutura e condições do teste. |

## Referências substituídas ou indisponíveis

- O catálogo reúne 49 URLs verificadas de documentação oficial, normas e práticas reconhecidas.
  Os seis links técnicos de [#29](external-http-links.md#referências-técnicas) tiveram seu
  conteúdo conferido. F20, F25, F29, F35, F46 e F47 são as URLs históricas correspondentes.
- A referência geral de tarfile continuava acessível. O link passou a apontar para
  Python 3.10 no guia de arquitetura. F39 e F41 usam os destinos canônicos observados após
  redirecionamento. Nenhum link técnico já usado nos guias foi confirmado como quebrado.
- A consulta da #30 pelo conector do GitHub retornou a issue completa e uma lista vazia
  de comentários, após falha no navegador de pesquisa. As demais issues
  relacionadas foram consultadas pelo mesmo conector.
- A versão HTML do manual GNU tar ficou inacessível pela navegação usada. A mesma informação
  foi verificada na seção 8.3.3 do PDF oficial, registrada como F49.
  [GNU tar 1.35](https://www.gnu.org/software/tar/manual/tar.pdf#page=158)

## Revisão após as demais issues

| Issue | Estado na base e impacto esperado | Decisões e documentos a reavaliar |
| --- | --- | --- |
| [#28](https://github.com/bireme/wordpress-modernizer/issues/28) | Retenção automática condicionada à conclusão e à validação do novo backup, limitada aos backups gerenciados. | R01/R02 e [recuperação](recovery.md), [implantação](deployment-requirements.md) e [segurança](security.md). |
| [#32](https://github.com/bireme/wordpress-modernizer/issues/32) | Separação proposta entre integridade intermediária e saúde completa após atualizar extensões. | W03/W04/W06, [operações](operations.md), [recuperação](recovery.md), [ADR-007](adrs/ADR-007-wpcli-capability-model.md) e [ADR-008](adrs/ADR-008-versioned-modernization-policy.md). |
| [#33](https://github.com/bireme/wordpress-modernizer/issues/33) | Autorização rastreável proposta para intervenções manuais. | R03/R04, [recuperação](recovery.md), [observabilidade](observability.md) e [ADR-002](adrs/ADR-002-fail-and-preserve.md). |
| [#34](https://github.com/bireme/wordpress-modernizer/issues/34) | Motivo da regressão e consistência entre status, logs e checkpoints. | W04/R02/A03, [observabilidade](observability.md), [operações](operations.md) e [recuperação](recovery.md). |
| [#36](https://github.com/bireme/wordpress-modernizer/issues/36) | Trabalho paralelo. Reavaliar inventário e preservação de filhos, estados transitórios por instalação, diagnóstico Multisite, autenticação de destino, permissões e temas registrados por plugin. A base já incorpora a exceção de backup para destino ausente de `23be60a`. | M01/M04/M06–M08, W04/W06, S04–S06, R01–R04, A02/A03 e H01–H03. Revisar [README](../README.md), [arquitetura](architecture.md), [ADR-006](adrs/ADR-006-nested-wordpress.md), [ADR-007](adrs/ADR-007-wpcli-capability-model.md), [configuração](configuration.md), [operações](operations.md), [recuperação](recovery.md), [Multisite](multisite.md), [segurança](security.md), [implantação](deployment-requirements.md), [observabilidade](observability.md) e [relatório HTTP](external-http-links.md). |

## Validação e limites

| Verificação | Resultado |
| --- | --- |
| `python -m pytest --cov --cov-report=term-missing` | 626 testes aprovados, 1 desmarcado (integração), cobertura de 87,61% ante o mínimo de 80%. Inclui o contrato local de serialização em PHP 7.4.3 e WP-CLI 2.10.0. |
| `ruff check .`, `ruff format --check .` | Aprovadas. |
| `python -m mypy src` | Aprovada com o mypy do ambiente do projeto, em 61 arquivos de código. |
| `python -m build` | Sdist e wheel gerados em diretório temporário usando Hatchling 1.33.0. |
| `python -m pip check` | Dependências instaladas compatíveis com os requisitos declarados. |
| `pip-audit` | Executado com consulta ao PyPI nos dois ambientes, com os alertas e a exceção de pacote local de A-14. |
| Integração com adesão explícita | O único teste marcado foi pulado pelo placeholder, que exige fixtures de laboratório. |
| Links internos e formatação do diff | 260 links internos de 27 documentos passaram na verificação de caminhos e âncoras. `git diff --check` passou. |

Execução local em Python 3.11.11. A matriz GitHub Actions 3.10–3.13 e o CodeQL foram inspecionados,
sem disparar workflows. Testes unitários e de contrato verificados localmente não demonstram
migração ponta a ponta em WordPress/MySQL/MariaDB/SSH reais, capacidade de restauração, compatibilidade
de plugins instalados ou política efetiva de acesso da infraestrutura.

## Critérios de aceitação da issue 30

| Critério | Evidência |
| --- | --- |
| Principais decisões revisadas quanto às referências | Catálogo por área, baseado no código e nos testes da revisão auditada. |
| Fontes utilizadas registradas ou vinculadas | Cada decisão vincula implementação e evidência. A origem contemporânea da referência está marcada quando identificada. |
| Prioridade às fontes oficiais das tecnologias | Tabela de referências oficiais e normas com títulos, URLs, escopo, versão aplicável e data da consulta. |
| Justificativas compreensíveis | Decisões indicam problema, motivação e procedimento, com inferências indicadas explicitamente. |
| Validade diante de novas versões | Condições por registro, matriz upstream comparada com a política interna e gatilhos das issues pendentes. |
| Referências obsoletas ou indisponíveis identificadas e corrigidas quando possível | EOL do PHP, limites da política de compatibilidade, atualização de edição e registro da consulta GNU tar indisponível. |
| Decisões sem fontes verificáveis identificadas | Mapeamento de lacunas nas colunas de fundamentação e no achado A-16, sem atribuição histórica presumida. |
| Organização para auditorias e correções futuras | IDs estáveis, índice no README e ligações com arquitetura, operações, recuperação e relatório HTTP. |
