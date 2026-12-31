# Gestor de roubos

Painel para Windows que acompanha as conversas do **seu próprio** bot de vendas no Telegram e aponta indícios de venda desviada: Pix para outro recebedor, link de outro grupo, pagamento por fora e cliente que pagou e não entrou.

- Roda no seu computador. O painel só abre em `127.0.0.1`.
- Não envia mensagens pelo bot.
- Compara as conversas com as vendas da plataforma e com os checkouts da Stripe.
- Guarda cópia das conversas pagas, caso alguém apague no Telegram.

## Como usar

1. Instale o Python 3.10 ou mais novo.
2. Baixe o projeto e abra `Abrir monitor.bat`.
3. Siga os cinco passos do primeiro acesso.

As instruções completas estão em [LEIA-ME.md](LEIA-ME.md).

## IA local (opcional)

Crie uma pasta `IA local` ao lado da pasta do programa. Coloque nela o `llama-server.exe`, do [llama.cpp](https://github.com/ggml-org/llama.cpp/releases), e um modelo `.gguf`. O projeto foi testado com um Qwen3.5 de 2B. A IA erra às vezes: cada alerta é um indício, não uma prova.

## Cuidados

- Use só em um bot que seja seu e respeite a privacidade dos clientes.
- Para comparar com as vendas, escreva o endereço da API da sua plataforma no `.env`: `PLATAFORMA_URL=https://...`. Ela precisa ter o mesmo formato que o `plataforma.py` espera.
- Nunca publique `.env`, `*.session`, `monitor.db`, `plataforma_acesso.bin`, `Provas/` nem `Copias/`. O `.gitignore` já deixa tudo isso de fora.
- Projeto independente, sem ligação com Telegram, Stripe ou plataformas de venda.

## Licença

[MIT](LICENSE)
