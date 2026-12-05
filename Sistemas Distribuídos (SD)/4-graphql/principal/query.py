import requests
import strawberry
import constants

from gql import Product

estoque = f"{constants.base_url_for('estoque')}/graphql"

GET_PRODUCTS_QUERY = """
    query {
        products {
            id
            nome
            categoria
            preco
            estoque
        }
    }
"""


def get_products() -> list[Product]:
    response = requests.post(
        estoque,
        json={"query": GET_PRODUCTS_QUERY},
        timeout=10,
    )

    response.raise_for_status()

    result = response.json()

    if errors := result.get("errors"):
        raise RuntimeError(f"GraphQL error: {errors}")

    products = result["data"]["products"]

    return [
        Product(
            id=strawberry.ID(str(p["id"])),
            nome=p["nome"],
            categoria=p["categoria"],
            preco=p["preco"],
            estoque=p["estoque"],
        )
        for p in products
    ]

