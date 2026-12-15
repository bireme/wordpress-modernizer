# Histórico de alterações

## 0.1.0 - Não publicado

- Versão inicial.
- Falhas por regressão de saúde informam a regressão, o primeiro erro fatal e o resultado da
  operação; checkpoint, manifesto e terminal registram o mesmo desfecho (#34).
- Checkpoints de Core toleram `PLUGIN_OR_THEME_CONFLICT` transitório até a última etapa, que
  exige a resolução da regressão tolerada; regressões críticas continuam interrompendo (#32).
