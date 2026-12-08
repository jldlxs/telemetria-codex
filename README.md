# Telemetria

Plugin independente de jldlxs para o Codex Desktop no macOS. O painel carrega as métricas ao abrir e consulta a conversa a cada seis segundos enquanto está visível. O indicador **Ao vivo** mostra quando as consultas estão chegando. Em caso de falha temporária, o painel preserva os últimos valores e tenta de novo.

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
| Duração dos turnos | Soma das durações registradas dos turnos encerrados, incluindo interrupções com duração disponível. |
| Tempo de comandos | União dos intervalos com início e fim registrados para execuções de comandos. Comandos paralelos contam uma vez durante a sobreposição. |
| Até o primeiro token | Última medição de TTFT registrada. Inclui a espera até o início da resposta. Medir a inferência isolada exige instrumentação adicional. |
| Limites da conta | Últimas amostras gravadas naquela sessão, com horário de observação e de renovação quando disponíveis. |
| Modelo e nível de raciocínio por turno | Último contexto registrado daquele turno. Campos ausentes aparecem como indisponíveis. |

**Turnos da conversa** reúne os turnos registrados da conversa e de seus subagentes, incluindo subagentes aninhados e turnos em andamento. Os turnos herdados do histórico do agente pai aparecem uma vez. Use **Mais antigos** para consultar as demais páginas.

O painel lê arquivos JSONL simples de sessões ativas ou arquivadas, vinculados aos UUIDs nos metadados. Esta versão aceita arquivos de até 128 MiB. Os totais de tokens e tempo correspondem à conversa selecionada. O tempo de comandos representa a duração observada entre início e fim. A cobertura depende dos eventos gravados pelo Codex e dos vínculos de subagentes disponíveis no índice ou nos registros locais.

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
