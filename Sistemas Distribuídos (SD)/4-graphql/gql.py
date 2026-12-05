import strawberry


@strawberry.type
class Product:
    id: strawberry.ID
    nome: str
    categoria: str
    preco: float
    estoque: int
