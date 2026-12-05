import json
import random
import threading
import pika
import constants
import infra
import messages
import crypto

MS_NAME = "promocoes"
EXCHANGE = constants.EXCHANGE_ECOMMERCE
QUEUE = constants.queue_for("promocoes")
INTERVALO = 15

keyring = crypto.get_keyring(MS_NAME)

with open("catalogo.json", "r", encoding="utf-8") as f:
    produtos = json.load(f)


categories_subscribed: set[str] = set()
subs_lock = threading.Lock()


def gerar_promocao():
    produto = random.choice(produtos)
    desconto = random.choice([5, 10, 15, 20, 25, 30, 40, 50])
    preco_promocional = round(produto["preco"] * (1 - desconto / 100), 2)

    return {
        "produto_id": produto["id"],
        "produto": produto["nome"],
        "categoria": produto["categoria"],
        "preco_original": produto["preco"],
        "preco_promocional": preco_promocional,
        "desconto": desconto,
    }


def consumer_worker():
    channel = infra.connect_consumer(
        EXCHANGE, QUEUE, ["interesse.promocao", "desinteresse.promocao"]
    )

    def callback(_, method, properties, body):
        if not crypto.verify_message(keyring, properties, body):
            return

        data = json.loads(body)
        categories: list[str] = data["categories"]

        with subs_lock:
            if method.routing_key == "interesse.promocao":
                print("inscrito em ", categories)
                return categories_subscribed.update(categories)

            if len(categories) == 0:
                print("cancelando inscrições")
                return categories_subscribed.clear()

            print("cancelando inscrições em ", categories)
            categories_subscribed.difference_update(categories)

    channel.basic_consume(QUEUE, callback, auto_ack=True)
    channel.start_consuming()


def main():
    conn = pika.BlockingConnection(pika.ConnectionParameters("localhost"))
    channel = conn.channel()

    thread = threading.Thread(target=consumer_worker, daemon=True)
    thread.start()

    channel.exchange_declare(EXCHANGE, "direct")
    routing_key = f"promocao.disponivel"

    try:
        while True:
            promocao = gerar_promocao()

            with subs_lock:
                is_subscribed = promocao["categoria"] in categories_subscribed

            if not is_subscribed:
                conn.sleep(INTERVALO)
                continue

            messages.publish(promocao, channel, MS_NAME, keyring, EXCHANGE, routing_key)

            print(
                f"[promocoes] {routing_key} | {promocao['produto']} "
                f"-{promocao['desconto']}% -> R$ {promocao['preco_promocional']:.2f}"
            )

            conn.sleep(INTERVALO)
    except KeyboardInterrupt:
        conn.close()


if __name__ == "__main__":
    main()
