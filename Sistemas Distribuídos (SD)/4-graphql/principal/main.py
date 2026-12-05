from collections.abc import AsyncGenerator
import random
import threading
from contextlib import asynccontextmanager

import pika
import strawberry
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection
from strawberry.fastapi import GraphQLRouter
from strawberry.scalars import JSON
from strawberry.subscriptions import (
    GRAPHQL_SSE_PROTOCOL,
    GRAPHQL_TRANSPORT_WS_PROTOCOL,
    GRAPHQL_WS_PROTOCOL,
)

import constants
import infra
import messages
import gql
from principal import rabbit, state, sse, query


@strawberry.input
class ProductOrderInput:
    id: strawberry.ID
    quantity: int


@strawberry.type
class ProductOrder:
    id: strawberry.ID
    quantity: int


@strawberry.type
class Order:
    id: strawberry.ID
    products: list[ProductOrder]


@strawberry.type
class PrincipalEvent:
    event: str
    data: JSON


def place_order(orders: list[ProductOrderInput], channel) -> Order:
    order_id = random.randint(1000, 9999)
    order = {
        "id": order_id,
        "products": [
            {"id": int(str(item.id)), "quantity": item.quantity} for item in orders
        ],
    }

    messages.publish(
        order,
        channel,
        rabbit.MS_NAME,
        rabbit.keyring,
        rabbit.EXCHANGE,
        "pedido.criado",
    )

    with state.orders_lock:
        state.orders_statuses.setdefault(order_id, {"status": "Pedido criado"})

    sse.notify("pedido.criado", order)

    return Order(
        id=strawberry.ID(str(order_id)),
        products=[
            ProductOrder(id=strawberry.ID(str(item.id)), quantity=item.quantity)
            for item in orders
        ],
    )


def remove_order(order_id: int, channel) -> bool:
    with state.orders_lock:
        current = state.orders_statuses.get(order_id)

        if current is None:
            return False

        status = current["status"]
        if status.startswith("Excluido") or status == "Enviado":
            return False

    messages.publish(
        {"id": order_id},
        channel,
        rabbit.MS_NAME,
        rabbit.keyring,
        rabbit.EXCHANGE,
        "pedido.excluido",
    )

    with state.orders_lock:
        state.orders_statuses[order_id] = {"status": "Excluido (usuario)"}

    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    pub_conn = pika.BlockingConnection(
        pika.ConnectionParameters(constants.RABBIT_HOST, heartbeat=600)
    )
    pub_channel = pub_conn.channel()
    pub_channel.exchange_declare(exchange=rabbit.EXCHANGE, exchange_type="direct")
    app.state.rabbit_channel = pub_channel

    thread = threading.Thread(target=rabbit.consumer_worker, daemon=True)
    thread.start()

    try:
        yield
    finally:
        pub_channel.close()
        pub_conn.close()


async def get_context(connection: HTTPConnection):
    return {"rabbit_channel": connection.app.state.rabbit_channel}


@strawberry.type
class Query:
    @strawberry.field
    async def products(self) -> list[gql.Product]:
        return await run_in_threadpool(query.get_products)


@strawberry.type
class Subscription:
    @strawberry.subscription
    async def notifications(self) -> AsyncGenerator[PrincipalEvent, None]:
        async for event, data in sse.subscribe():
            yield PrincipalEvent(event=event, data=data)


@strawberry.type
class Mutation:
    @strawberry.mutation
    def create_order(
        self,
        info: strawberry.Info,
        order_list: list[ProductOrderInput],
    ) -> Order:
        return place_order(order_list, info.context["rabbit_channel"])

    @strawberry.mutation
    def delete_order(self, info: strawberry.Info, id: strawberry.ID) -> bool:
        try:
            order_id = int(str(id))
        except ValueError:
            return False

        return remove_order(order_id, info.context["rabbit_channel"])

    @strawberry.mutation
    def subscribe_promo(
        self,
        info: strawberry.Info,
        email: str,
        categories: list[str],
    ) -> bool:
        messages.publish(
            {"email": email, "categories": categories},
            info.context["rabbit_channel"],
            rabbit.MS_NAME,
            rabbit.keyring,
            rabbit.EXCHANGE,
            "interesse.promocao",
        )
        return True

    @strawberry.mutation
    def unsubscribe_promo(
        self,
        info: strawberry.Info,
        email: str,
        categories: list[str],
    ) -> bool:
        messages.publish(
            {"action": "unsubscribe", "email": email, "categories": categories or []},
            info.context["rabbit_channel"],
            rabbit.MS_NAME,
            rabbit.keyring,
            rabbit.EXCHANGE,
            "interesse.promocao",
        )
        return True


schema = strawberry.Schema(
    query=Query,
    mutation=Mutation,
    subscription=Subscription,
)

graphql_app = GraphQLRouter(
    schema,
    context_getter=get_context,
    subscription_protocols=[
        GRAPHQL_TRANSPORT_WS_PROTOCOL,
        GRAPHQL_WS_PROTOCOL,
        GRAPHQL_SSE_PROTOCOL,
    ],
)

app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(graphql_app, prefix="/graphql")


if __name__ == "__main__":
    infra.run("principal.main:app", rabbit.MS_NAME)
