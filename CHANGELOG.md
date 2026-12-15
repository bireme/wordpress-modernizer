# Histórico de alterações

## 0.1.0 - Não publicado

- Versão inicial.
- Falhas por regressão de saúde informam a regressão, o primeiro erro fatal e o resultado da
  operação; checkpoint, manifesto e terminal registram o mesmo desfecho (#34).
- Checkpoints de Core toleram `PLUGIN_OR_THEME_CONFLICT` transitório até a última etapa, que
  exige a resolução da regressão tolerada; regressões críticas continuam interrompendo (#32).
- Novo comando `status <id>`, somente leitura: lista as execuções e indica a etapa que falhou,
  o motivo, o log e se a execução mais recente pode ser retomada.
- `resume <id> --last` retoma a execução real mais recente sem exigir o run ID.
- **Mudança de comportamento:** `resume` passa a retornar `2` quando devolve um manifesto
  `UPDATE_FAILED_PRESERVED`, como `migrate`, `update` e `pipeline`. Automações que tratavam o
  código `0` do `resume` como sucesso devem considerar o novo código.
