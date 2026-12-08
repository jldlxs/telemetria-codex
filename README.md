# Telemetria

Plugin independente de jldlxs para o Codex Desktop no macOS. O painel consulta o registro a cada 500 ms enquanto está visível e atualiza o cronômetro dos turnos em andamento. A barra em movimento indica atividade. Os tokens sobem quando o Codex grava novos contadores, geralmente ao concluir uma resposta do modelo. Em caso de falha temporária, o painel preserva os últimos valores e tenta de novo.

## Instalação no macOS

Use uma versão do Codex Desktop com suporte a Conversation Panels, a CLI do Codex e Python 3.9 ou superior disponível como `python3` no ambiente do aplicativo.

```sh
codex plugin marketplace add jldlxs/telemetria-codex
codex plugin add telemetria@jldlxs
```

Abra uma conversa local no Codex Desktop. No painel direito, escolha **+ → Mais ferramentas → Plugins e MCPs → Telemetria**. Caso a extensão ainda não apareça, reinicie o aplicativo e abra a conversa novamente. Se o aplicativo não enviar o contexto da conversa, o painel aceita o UUID exato da sessão local.

Ao atualizar uma instalação existente, atualize o marketplace, encerre o aplicativo por completo com **⌘Q** e abra-o novamente. Isso inicia o servidor da versão nova para as conversas que já estavam abertas.

## Métricas e cobertura

| Métrica | Origem |
| --- | --- |
| Entrada, saída, cache e raciocínio | Último contador cumulativo `total_token_usage` registrado no arquivo da sessão. Percentual de cache calculado sobre a entrada. |
| Tokens por turno | Contador cumulativo `turn_token_usage` quando disponível. Para registros antigos, usa as diferenças entre contadores da sessão atribuíveis ao turno. |
| Tempo total | Duração registrada ou calculada entre início e fim. O contador em andamento usa o horário de início. |
| Inferência estimada | Janela entre o início do turno e a última resposta registrada, descontando os intervalos observados de ferramentas. Pode incluir preparação, fila, rede ou outras esperas. |
| Ferramentas locais | União dos intervalos gravados de comandos, alterações de arquivos e chamadas MCP marcadas como locais. Intervalos paralelos contam uma vez. |
| Até o primeiro token | Última medição de TTFT registrada. |
| Limites da conta | Últimas amostras da sessão e, quando há amostras comparáveis com o mesmo horário de renovação, variação observada do limite compartilhado em pontos percentuais. |
| Modelo e nível de raciocínio por turno | Último contexto registrado daquele turno. Campos ausentes aparecem como indisponíveis. |

**Turnos da conversa** exibe cada turno de subagente dentro do turno que o acionou. Quando o registro não permite determinar o vínculo, o turno fica visível com a indicação de vínculo indisponível. Os turnos herdados do histórico do agente pai aparecem uma vez. Use **Mais antigos** para consultar as demais páginas.

O painel lê arquivos JSONL simples de sessões ativas ou arquivadas, vinculados aos UUIDs nos metadados. Quando o Codex divide a conversa em segmentos, o painel segue os vínculos do histórico e respeita o ponto de corte do segmento anterior. Esta versão aceita arquivos de até 128 MiB. Os totais de tokens e tempo correspondem à conversa selecionada, e cada subagente tem suas próprias métricas no histórico. A cobertura depende dos eventos gravados pelo Codex e dos vínculos de subagentes disponíveis no índice ou nos registros locais.

## Dados locais

O processo local usa exclusivamente stdio para comunicar com o Codex e abre os registros em modo de leitura. Consulta arquivos em `~/.codex/sessions` e `~/.codex/archived_sessions` (ou sob `CODEX_HOME`, quando fornecido ao processo). O índice SQLite local é consultado em modo de leitura para localizar o vínculo e o arquivo de cada subagente. O painel recebe métricas, o identificador da sessão, modelo, nível de raciocínio e identificação curta do subagente.

## Desenvolvimento

Para instalar a partir de uma cópia extraída do ZIP, execute `codex plugin marketplace add .` na pasta `telemetria`, junto de `.agents/plugins/marketplace.json`. Em seguida, execute `codex plugin add telemetria@jldlxs`. Node.js é necessário para alterar e recompilar a interface.


```sh
npm ci
npm run build
npm test
```

O build gera `plugins/telemetria/server/panel.html`, já incluído para instalação direta. Os avisos das dependências distribuídas com a interface ficam em `plugins/telemetria/THIRD-PARTY-NOTICES.txt`.

## Distribuição

O repositório funciona como marketplace Git do Codex. As versões são distribuídas como prévias. A instalação, a descoberta e a seleção da conversa foram verificadas pelo App Server, e a interface foi testada com um host simulado.

Uma listagem no diretório oficial da OpenAI requer identidade verificada. A submissão de MCP local depende de autorização prévia da organização e de aprovação na revisão. Consulte o [guia de publicação](https://developers.openai.com/plugins/deploy/submission) e os [requisitos para plugins de execução local](https://developers.openai.com/plugins/deploy/desktop-only).
