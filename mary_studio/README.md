# Mary Studio — MVP editorial

Aplicação Streamlit independente, na branch `agent/mary-studio`. A aplicação pública
`mary2/app.py` permanece intacta.

## Rodar

Na raiz do repositório, instale `requirements.txt` e execute:

```powershell
python -m streamlit run mary_studio/app.py
```

No Streamlit Cloud, crie uma **segunda aplicação** apontando ao mesmo repositório,
branch `agent/mary-studio`, caminho `mary_studio/app.py`. Use Secrets privados:

```toml
MARY_STUDIO_ACCESS_PASSWORD = "defina-uma-senha-forte"
OPENROUTER_API_KEY = "sua-chave"
MARY_DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
MARY_DIRECTOR_MODEL = "deepseek/deepseek-v4.1-flash-1017"
# MARY_FALLBACK_MODEL = "id-do-modelo-alternativo"
```

O portão de acesso usa o comparador existente de Mary Core; o limite de tentativas
é por sessão, não uma proteção global contra abuso. Não compartilhe a URL ou os
Secrets com usuários finais. Nenhuma chave é incluída no projeto exportado.

## Fluxo

1. Informe roteiro, ordem, rota e os subsídios. A intenção autoral fica em
   **Descreva o que acontece**.
2. Os três canais são obrigatórios por padrão, inclusive para instruções que só descrevem uma ação. Desmarque um canal apenas quando desejar omiti-lo. O modelo organiza um plano interno de guias; a interface mostra esse plano.
   O redator descritivo usa o prompt isolado existente; o verbal usa o prompt
   direto atual. Os três canais são guardados separadamente.
3. Edite ou refaça um canal. Os demais ficam intactos. Alterações invalidam
   o parecer; mudanças nos subsídios exigem nova geração. A geração inicial
   é transacional: falhas não substituem o rascunho anterior.
4. Valide com o Diretor existente e a revisão editorial independente, confrontando
   a intenção original. A validação não equivale à aprovação autoral.
5. Exporte a linha A:T (TSV, células vazias preservadas; falas codificadas com
   `Interpretar Nome:` para o contrato atual). A linha aprovada pode também
   ser salva como variante agrupada.
6. Prepare e revise o contexto sugerido e avance. Apenas a memória local e
   os fatos relevantes são atualizados. Os demais subsídios permanecem editáveis.
7. Baixe o JSON do projeto periodicamente: a sessão Streamlit não é persistente.
   Para rotas divergentes, salve o JSON no ponto de escolha e abra uma cópia
   separada por rota, alterando manualmente o identificador de rota.

## Limites desta primeira entrega

- Nenhuma alteração no runtime público, nenhuma escrita automática em Google Sheets,
  nenhuma aba criada e nenhum deployment efetuado. A exportação preserva o cabeçalho
  A:T, mas o runtime antigo ainda interpreta guias e pode consultar a LLM.
- O banco editorial de variantes exporta os três segmentos com identificador de
  grupo e linha; não combine grupos arbitrariamente. O seletor determinístico,
  marcadores @VARIANTE e fallback ficam para a fase seguinte após validação autoral.
- A rota editorial é um metadado do JSON/variantes; a coluna Roteiro e os controles
  autorais do TSV devem ser configurados de acordo com a sintaxe real de CONFLITO.
- O contexto é mantido na sessão/backup JSON. A memória permanente/física é
  fornecida quando a caixa de inclusão estiver marcada; não existe seleção semântica automática.
- O Diretor pode reprovar ou retornar erro técnico: o rascunho permanece
  editável. Um parecer não aprovado não habilita exportação de novas linhas.
- Teste com modelos reais e valide algumas linhas antes de publicar em produção.

## Testes locais

`python -m unittest discover -s tests -p "test_mary_studio*.py"`
