# Configuração

Copie `config.example.yaml` para um arquivo local ignorado pelo Git. Esse `config.yaml` contém a
topologia e as referências específicas do servidor/ambiente; as variáveis de ambiente contêm os
valores secretos. `EnvironmentSecretProvider` gera um erro operacional quando falta uma
referência. Um futuro adaptador de cofre precisa apenas implementar `SecretProvider`.

## Runtimes PHP e destino WordPress

Configure caminhos absolutos e a versão esperada de cada PHP. `current` é obrigatório quando o
mapa não está vazio e identifica o runtime final; outros nomes podem ser adicionados sem mudança
de código:

```yaml
latest_wordpress: "7.1"
wpcli_binary: /usr/local/bin/wp
php_runtimes:
  "7.4":
    binary: /usr/bin/php7.4
    version: "7.4"
  "8.2":
    binary: /usr/bin/php8.2
    version: "8.2"
  current:
    binary: /usr/bin/php8.5
    version: "8.5"
```

`latest_wordpress` é um número estável explícito aprovado pela organização, não a palavra
`latest` nem uma consulta automática à versão publicada. O exemplo `7.1` é ilustrativo;
o código não comprova disponibilidade ou aprovação organizacional. O resolvedor aceita
as famílias 6.9, 7.0 e 7.1 declaradas em `FINAL_COMPATIBILITY`, incluindo patches.
A rota final exige PHP `current` entre 8.1 e 8.5; o checkpoint 6.8 exige 8.1 a 8.4.
O alvo não pode ser anterior à versão detectada e, para a rota legacy, deve superar 6.8.
`update` e `pipeline` exigem rota pronta, inclusive em dry-run. `migrate` pode ser planejado e
executado com a rota de modernização bloqueada, sujeito às capacidades e às verificações das
etapas de migração. Quando uma etapa recebe runtime explícito, ele continua sujeito à sua
validação.
Não há scraping durante `plan`; o valor resolvido fica preso ao manifesto do run.
O binário existir não basta: `plan` executa somente `<binary> -v`,
confirma a família real e rejeita divergências. Os valores são argumentos estruturados, não
comandos shell configuráveis.

Para adicionar um checkpoint, acrescente um `LegacyCheckpoint` à política central em
`domain/modernization.py`, declare um `PhpRuntimeRequirement` exato ou mínimo e incremente a
revisão. O planner, pipeline, state e resume consomem a coleção declarativa sem novos desvios
procedurais. Uma futura rota ANCIENT também pode baixar `automatic_minimum` e declarar checkpoints
PHP 5.6/7.2 na mesma política. `core_checkpoints` ainda é aceito pelo modelo por
compatibilidade, mas uma lista não vazia bloqueia o planejamento operacional com
`TARGET_POLICY_CONFIGURATION_REQUIRED`. Omita-o ou use `[]`; ele não personaliza a rota.

## Plugins gerenciados

A lista pública, padronizada e compartilhada de plugins gerenciados fica separadamente em
`plugins.yaml`. Esse arquivo é versionado junto com a aplicação e é a única fonte da lista. A
aplicação sempre o carrega de sua localização fixa na distribuição; não existe opção de YAML,
variável de ambiente ou argumento de linha de comando para escolher outro caminho. Assim, basta
continuar passando somente a configuração local do servidor:

```bash
wp-modernizer --config config.yaml inventory example-site
```

Cada item de `managed_plugins` em `plugins.yaml` é validado antes da execução, inclusive slug,
repositório, branch, estratégia e política para alterações locais. Ausência, falha de leitura,
YAML malformado ou estrutura inválida interrompem o carregamento com um erro de configuração.

Cada instalação informa um servidor de origem, um ambiente de origem (`production` ou `test`),
um caminho absoluto de origem, um destino de TESTE opcional e IDs permitidos de endpoints de
banco de dados de teste. `allowed_database_endpoints` é validado como uma allowlist exclusivamente
de destinos TESTE; incluir PRODUÇÃO nesse campo é erro de configuração. Apelidos e substituições
exatas de bancos são explícitos. O modernizer opera somente sobre schemas previamente
provisionados pela infraestrutura.

## Diretório de estado

`state_directory` sustenta o mecanismo de falha com preservação e o comando `resume`. Antes de
uma execução real de `migrate`, `update`, `pipeline` ou `resume`, o modernizer cria o diretório
quando ele ainda não existe e comprova, com um arquivo temporário, que consegue gravar e ler o
estado. A operação mutável é recusada antes das sondagens e das alterações no destino se essa
comprovação falhar.

Em container, **`state_directory` deve estar em um volume persistente**. Configure-o para um
caminho montado que sobreviva à recriação, reinicialização ou substituição do container. Um
caminho gravável dentro da camada efêmera do container pode passar no preflight, mas não oferece
a durabilidade necessária para investigar uma falha e executar `resume`; o modernizer não tenta
inferir genericamente a persistência do filesystem.

## Bancos de dados

A origem e o destino têm resoluções independentes. A porta de inspeção remota lê somente
`<source_path>/wp-config.php` e `<source_path>/wp-includes/version.php` por SSH/SFTP. O primeiro
extrai os literais `DB_NAME`, `DB_HOST`, `DB_USER`, `DB_PASSWORD` e
`$table_prefix`, inclusive em `--dry-run`. Ela usa a mesma autenticação e a mesma verificação de
host key do transporte, sem copiar a árvore para o destino e sem executar WP-CLI, PHP ou o
bootstrap do WordPress em PRODUÇÃO. O conteúdo integral do arquivo e seus segredos nunca são
incluídos em logs ou exceções.

Depois que endpoint e schema da origem são resolvidos, `siteurl` é lida de
`<table_prefix>options` por um `SELECT` MySQL fixo e limitado. A conta MySQL de PRODUÇÃO deve ser
somente-leitura. A descoberta não executa escrita no banco da origem.

`databases:` aceita apenas endpoints configurados/controlados de TESTE (`DatabaseConfig`).
Bancos de PRODUÇÃO não precisam e não podem ser cadastrados ali. A descoberta cria uma
`SourceDatabaseConnection` diretamente dos literais remotos, sem enumerar endpoints cadastrados
ou consultar endpoints de TESTE para localizar a origem. `allowed_database_endpoints` continua
exclusivamente uma allowlist destrutiva de TESTE e nunca é ampliada pela descoberta.

Sem porta explícita em `DB_HOST`, a conexão tenta 6612 e somente em caso de
`ENDPOINT_UNAVAILABLE` tenta 3306. `AVAILABLE` encerra a descoberta com sucesso.
`AUTHENTICATION_DENIED`, `SCHEMA_NOT_FOUND`, `CONFIGURATION_INSUFFICIENT` e `UNKNOWN`
interrompem sem fallback: trocar de serviço ocultaria uma falha que precisa ser corrigida.
Uma porta explícita válida (1–65535) é a única tentada. Falhas são sanitizadas; sockets e formatos
ambíguos são recusados.

A conexão de PRODUÇÃO é efêmera: `DB_USER` e `DB_PASSWORD` não entram em logs, exceções,
`repr()`, manifestos, state ou recovery data, nem em argumentos de subprocessos. O cliente MySQL
recebe as credenciais em `--defaults-extra-file` temporário com permissão `0600`, removido em
sucesso e erro. O snapshot de conexão guarda apenas metadados não secretos. Antes de retomar a cópia do banco,
`resume` relê o `wp-config.php`, redescobre a conexão e exige banco, host e porta iguais ao snapshot;
usuário e senha podem mudar e não são comparados nem persistidos no estado.

O nome da origem é sempre descoberto do `DB_NAME` remoto. Quando ele segue exatamente
`wp_<name>_prod`, o candidato automático é `wp_<name>_tst`. A busca usa igualdade exata e ocorre
somente nos schemas dos endpoints autorizados cujo `environment` é `test`; não existe busca por
similaridade.

`database_override` dentro da instalação tem precedência absoluta e deve conter o nome completo
de um schema já provisionado. `database_aliases` contém nomes completos alternativos, também
comparados de forma exata; eles são considerados junto ao candidato convencional e, portanto,
dois nomes existentes causam erro de ambiguidade. O mapa global `database_overrides` continua
aceito por compatibilidade, com precedência menor que o override da instalação. Ausência ou
ambiguidade sempre interrompe a operação para provisionamento/correção pela infraestrutura.
Não existe opção pública nem comando para criação de banco. Configurações antigas contendo
`allow_create`, com qualquer valor, são recusadas com uma orientação explícita de migração:
remover a chave e solicitar o provisionamento do schema de TESTE.

`database_override` e o mapa legado `database_overrides` alteram apenas o nome de destino. Eles
nunca substituem os valores descobertos na origem.

O domínio é inferido individualmente de `source_path`, relativamente à raiz de
`allowed_app_roots`: `/home/apps/example.org/wp-example/htdocs` sob `/home/apps` identifica
`example.org`. Instalações diferentes podem pertencer a domínios diferentes. `destination_path`
é opcional: omitido, usa o mesmo caminho de `source_path` no servidor operacional de TESTE.
Um caminho explícito continua permitido como exceção.

Na migração de configurações antigas, remova `organizational_domain` e
`source_database_endpoint`: ambos foram removidos do YAML e são rejeitados.

A convenção de URLs usa o domínio inferido. Para
`bireme.org`, a URL de produção `https://boletin.bireme.org` resulta em
`https://boletin.teste.bireme.org`, enquanto `https://bireme.org` resulta em
`https://teste.bireme.org`. O path da URL é preservado. Uma instalação excepcional pode definir
`test_url`; o valor explícito prevalece, mas não pode reutilizar o hostname de produção.

## Transporte SSH

Cada servidor escolhe o transporte explicitamente em `authentication`. O cenário principal de
implantação usa `password`, com `username_secret` e `password_secret` apontando para entradas do
`SecretProvider`:

```yaml
servers:
  source-example:
    host: source.example.org
    port: 22
    environment: production
    username_secret: PROD_EXAMPLE_USERNAME
    authentication: password
    password_secret: PROD_EXAMPLE_PASSWORD
    host_key_policy: strict
```

O valor da senha não pertence ao YAML. O adapter SSH por senha obtém usuário e senha somente no momento da
conexão e os fornece à API do Paramiko, sem passar credenciais ao shell ou a subprocessos. `authentication: key` continua
disponível com `private_key` e usa OpenSSH/rsync; os dois mecanismos são adapters separados.

Com `host_key_policy: strict`, chaves desconhecidas ou alteradas são rejeitadas.
Paramiko carrega `~/.ssh/known_hosts` da conta operacional e, se configurado, adiciona
`known_hosts_file`. No transporte por chave, `known_hosts_file` define o
`UserKnownHostsFile` do OpenSSH, substituindo sua lista padrão de arquivos de usuário.
Exemplo: `/etc/wp-modernizer/known_hosts`. O arquivo deve ser provisionado
antes do preflight por um canal confiável. Não use `accept-new` em produção.

## Caminhos locais e observabilidade

Caminhos relativos, como `state_directory: ./state`, são resolvidos a partir do diretório
corrente do processo, não do diretório do YAML. Para operação previsível, prefira um caminho
absoluto externo à instalação e persistente. `allowed_app_roots` deve ser uma lista não vazia:

```yaml
allowed_app_roots:
  - /home/apps
```

`observability.json_stdout`, `observability.log_file` e `observability.otel_enabled` são
validados, mas não consumidos pelo CLI/composition root. Os logs usam
`<state_directory>/logs/`; `--json` controla a saída CLI. Veja [observabilidade](observability.md).
