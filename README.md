# NAO Talk

Assistente de voz em português para o robô humanoide **NAO**. O robô capta a fala pelo microfone e envia o áudio ao servidor pela rede. O servidor transcreve, gera a resposta com um LLM, aciona ações reais do robô (*tool calling*) e devolve a resposta em áudio para o NAO falar.

```
NAO (microfone) ──TCP──▶ Servidor: STT → LLM + tools → TTS ──TCP──▶ NAO (alto-falante)
```

## Componentes

| Etapa | Tecnologia |
|---|---|
| Detecção de fala | WebRTC VAD |
| Transcrição (STT) | [faster-whisper](https://github.com/SYSTRAN/faster-whisper) |
| Resposta (LLM) | Modelos via [OpenRouter](https://openrouter.ai), com *tool calling* |
| Síntese de voz (TTS) | [Piper](https://github.com/rhasspy/piper), voz `pt_BR-faber-medium` |
| Cliente no NAO | `arecord`, `nc` e `aplay` ([`client.sh`](voice_assistant/scripts/client.sh)) |

## Ações do robô

O LLM pode chamar estas ferramentas: consultar a bateria, acender e apagar o LED do peito, acender e apagar os olhos, e mover a cabeça para a esquerda, para a direita ou de volta ao centro. Comandos compostos, como "acenda o LED do peito e os olhos", acionam várias ferramentas na mesma resposta.

## Resultados

Avaliação com 24 comandos de voz gravados ([`dataset_teste/`](voice_assistant/dataset_teste)), usando `openai/gpt-4o-mini`:

- **Tool calling:** 24 de 24 comandos acionaram a ferramenta correta (100%).
- **Latência LLM + TTS:** mediana de 2,0 s.
- **Fim a fim pela rede:** mediana de 7,4 s entre o início da fala e a chegada da resposta em áudio.

Relatórios completos: [LLM e TTS](voice_assistant/dataset_teste/relatorio_metricas_llm_tts.md) e [fim a fim via TCP](voice_assistant/dataset_teste/relatorio_metricas_end_to_end_tcp.md).

## Como rodar

O código fica em [`voice_assistant/`](voice_assistant). Instalação, configuração da chave do OpenRouter e execução do servidor e do cliente estão no [README do projeto](voice_assistant/README.md). Em resumo:

```bash
# Servidor
cd voice_assistant
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # preencha OPENROUTER_API_KEY
python -m src.main --mode tcp-stream-server --host 0.0.0.0 --port 50007

# No NAO
cd voice_assistant/scripts
./client.sh <ip-do-servidor> 50007
```

## Documentação

- [Documentação técnica e científica](voice_assistant/docs/documentacao_tecnica_cientifica.md)
- Diagramas PlantUML da arquitetura e dos fluxos em [`voice_assistant/docs/`](voice_assistant/docs)
- [Dataset de teste](voice_assistant/README_DATASET_TESTE.md)
