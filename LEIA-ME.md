# Gestor de roubos do seu bot no Telegram

Lê as conversas entre os clientes e o seu bot de vendas e monta um relatório com os casos para conferir. Ele não envia mensagens e não altera o webhook que a plataforma usa.

## O que ele aponta

- Pix gerado pelo bot para um recebedor diferente do seu.
- Bot mandando link de um grupo que não é seu, ou cliente entrando em outro grupo onde o seu bot é administrador.
- Cliente dizendo que pagou e não entrou, que caiu em outro grupo ou que estranhou quem recebeu (lido pela IA).
- Bot ou cliente falando em pagar por fora, a outra pessoa, contato ou bot (lido pela IA).
- Sinal de pagamento de quem está fora do seu grupo.
- Sinal de pagamento sem venda correspondente na plataforma.

## Antes de começar

1. Instale o Python 3.10 ou mais novo (python.org). No Windows, marque "Add Python to PATH".
2. Tenha o token do bot de vendas, no @BotFather, em `/mybots`, "API Token". **Não clique em Revoke**: isso desliga a plataforma do bot.
3. Crie um `api_id` e um `api_hash` em my.telegram.org, em "API development tools".
4. A IA é opcional e roda neste computador, sem chave: fica na pasta `IA local`, ao lado da pasta do programa. Sem essa pasta, dá para usar uma chave da Anthropic (platform.claude.com). Sem nenhuma das duas, só as leituras da IA ficam de fora.
5. Deixe o seu bot como administrador dos seus grupos.

Tokens e chaves são senhas. Digite só no programa, nunca em conversa.

## Usar

Dê dois cliques em `Abrir monitor.bat`. Na primeira vez ele instala o que precisa (com internet) e abre o painel no navegador. O painel só funciona neste computador.

1. Siga os cinco passos do primeiro acesso. **Comece com um bot de teste** e só depois use o bot de vendas.
2. No último passo, clique em Verificar. Ele confere se o webhook da plataforma continua igual.
3. Clique em Ligar monitor, mande `/start` no bot e veja se ele responde.

Deixe o computador ligado e a janela preta do programa aberta: o monitor funciona dentro dela. A página do navegador pode ser fechada. Para encerrar tudo, feche a janela preta. Se o monitor estava ligado, ele liga sozinho na próxima vez.

- **Início**: primeira tela. Mostra se há algo para conferir, o que depende de você e o que está sendo vigiado.
- **Clientes**: quem recebeu cobrança, com ou sem confirmação do bot, e a conversa inteira. Dá para procurar pelo nome.
- **Alertas**: o que apareceu, com a conversa ao lado. Dá para marcar como conferido.
- **Ajustes, Quem recebe**: quem recebe os Pix. Aceite só nomes que são seus.
- **Checkouts da Stripe**: o painel abre sozinho cada link que o bot mandou, sem clicar em nada, e mostra em **Clientes** quais foram pagos. Só funciona nas primeiras 24 horas do link, então deixe o painel aberto.
- **Provas**: a conversa de quem pagou é guardada na pasta `Provas`, em um arquivo novo a cada mudança. Se uma mensagem sumir do Telegram depois de lida, o painel avisa e a cópia continua aqui. Faça cópia dessa pasta em outro lugar e não edite os arquivos.
- **Tempo real**: com o monitor ligado, cada mensagem nova é copiada em poucos segundos. O computador não suspende sozinho por falta de uso enquanto ele estiver ligado, mas desligar, fechar a tampa do notebook ou fechar a janela preta para a cópia.
- **Vendas**: entre com o e-mail e a senha da plataforma para ver os pagamentos gerados e pagos, comparados com as conversas. A senha não é guardada; o acesso vale cerca de 7 dias e fica cifrado neste computador. O CSV é opcional. Ele precisa ter data e pelo menos uma destas colunas: ID do Telegram, usuário ou txid.
- **Ajustes, Conexão**: desliga o monitor, verifica a conexão e lê as mensagens antigas que o Telegram ainda entrega.
- **Ajustes, Preferências**: IA, chaves, frase de pagamento confirmado, grupos, recebedores e relatório em arquivo.
- **Leitura por IA**: lê o que os clientes escrevem e cada texto diferente do bot, e aponta pagamento por fora, outro recebedor, outro grupo e quem pagou e não entrou. Ela erra às vezes. O botão Desligar IA fecha tudo na hora e devolve a memória.

Ao trocar para outro bot, as conversas do anterior vão para uma cópia (`monitor do bot ... .db`) na pasta do programa, e o painel começa do zero.

O `relatorio.html` mostra todos os casos, inclusive os já conferidos no painel.

### Pelo terminal

Quem preferir pode usar `python monitor.py` com `configurar`, `verificar`, `monitorar`, `historico`, `vendas arquivo.csv`, `relatorio` ou `limpar 90`. Não use junto com o monitor ligado no painel.

## O que ele não enxerga

- Conversas do cliente com outros bots, nem grupos onde o seu bot não está.
- Desvio feito depois do pagamento, dentro do gateway, quando o recebedor do Pix é o mesmo. Isso só aparece comparando com o extrato do gateway.
- Pix enviado só como imagem de QR Code e o conteúdo das fotos de comprovante.
- Mensagens apagadas antes de serem lidas.

Cada caso é um indício. Link de outro grupo pode ser uma oferta sua, e um recebedor diferente pode ser troca de gateway.

## Dados dos clientes

As conversas ficam em `monitor.db`, neste computador. Com a IA deste computador, nada sai daqui. Se em vez dela você usar uma chave da Anthropic, só trechos das conversas em que o cliente escreveu algo vão para lá, sem nome nem usuário, e com CPF, telefone, e-mail e código Pix mascarados. Não compartilhe `.env`, `sessao_bot.session`, `monitor.db`, `plataforma_acesso.bin` nem as cópias `monitor do bot ... .db`. O painel não apaga conversas. A pasta `Copias` guarda uma cópia por dia do banco, as 14 últimas, e também não deve ser compartilhada.

Se aparecer um caso forte, guarde uma cópia do `monitor.db` antes de qualquer limpeza e não edite o arquivo.
