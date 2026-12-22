"""Move a whole product to another line (and type), and prune empty products.

`update_product` files entries into a product by name, so re-filing a product's
entries elsewhere creates a new product and leaves the old one empty. `move_product`
re-parents the product itself instead: its id, metadata, and entries stay; only its
line (and so its type and folder) and optionally its name change. Kept files that
already moved keep their place within the product (`File.subpath`); the next
`reorganize` moves them to the new folder.

A line left with no products is deleted, with its aliases, unless asked not to.
`delete_empty_products` removes products no entry points at, for cleaning up after
earlier re-filing.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func
from sqlmodel import Session, col, select

from ..errors import UsageError
from ..model import Entry, Product, ProductLine, ProductLineAlias, ProductType
from ..paths import folder_key
from .names import clean_name, normalize_name
from .update_product import (
    UpdateProductRequest,
    _Outcome,
    _resolve_line,
    _resolve_type,
)


def _coordinates(session: Session, line_id: int) -> tuple[ProductLine, ProductType]:
    line = session.get(ProductLine, line_id)
    assert line is not None
    product_type = session.get(ProductType, line.product_type_id)
    assert product_type is not None
    return line, product_type


def _product_count(session: Session, line_id: int) -> int:
    return session.exec(
        select(func.count())
        .select_from(Product)
        .where(col(Product.product_line_id) == line_id)
    ).one()


def _delete_line_if_empty(session: Session, line_id: int) -> str | None:
    if _product_count(session, line_id):
        return None
    line, product_type = _coordinates(session, line_id)
    name = f"{product_type.name}/{line.name}"
    session.exec(
        delete(ProductLineAlias).where(col(ProductLineAlias.product_line_id) == line_id)
    )
    session.delete(line)
    session.flush()
    return name


def move_product(
    session: Session,
    product_id: int,
    product_type: str,
    product_line: str,
    new_name: str | None = None,
    create_line: bool = False,
    create_type: bool = False,
    delete_empty_line: bool = True,
) -> dict[str, Any]:
    """Re-parent one product, or raise `UsageError` and change nothing."""
    product = session.get(Product, product_id)
    if product is None:
        raise UsageError(f"No product with id {product_id}.")
    old_line, old_type = _coordinates(session, product.product_line_id)
    old = f"{old_type.name}/{old_line.name}/{product.name}"

    request = UpdateProductRequest(
        entry_ids=[],
        product_type=product_type,
        product_line=product_line,
        create_line=create_line,
        create_type=create_type,
    )
    outcome = _Outcome()
    destination_type = _resolve_type(session, request, outcome)
    destination = _resolve_line(session, request, destination_type, outcome)
    assert destination.id is not None

    name = clean_name(new_name) if new_name is not None else product.name
    if not name:
        raise UsageError("new_name must not be empty.")
    siblings = session.exec(
        select(Product)
        .where(col(Product.product_line_id) == destination.id)
        .where(col(Product.id) != product.id)
    ).all()
    for other in siblings:
        if normalize_name(other.name) == normalize_name(name):
            raise UsageError(
                f"Line {destination.name!r} already has a product named "
                f"{other.name!r} (id {other.id}). Merge by re-filing its entries "
                "with update_product instead."
            )
        if folder_key(other.name) == folder_key(name):
            raise UsageError(
                f"The product name {name!r} would share a folder with "
                f"{other.name!r} (id {other.id}) in line {destination.name!r}."
            )

    product.product_line_id = destination.id
    product.name = name
    session.add(product)
    session.flush()

    deleted_line = None
    if delete_empty_line and old_line.id != destination.id:
        assert old_line.id is not None
        deleted_line = _delete_line_if_empty(session, old_line.id)
    entries = session.exec(
        select(func.count())
        .select_from(Entry)
        .where(col(Entry.product_id) == product.id)
    ).one()
    return {
        "product_id": product.id,
        "from": old,
        "to": f"{destination_type.name}/{destination.name}/{product.name}",
        "entries": entries,
        "created": {"type": outcome.created_type, "line": outcome.created_line},
        "deleted_line": deleted_line,
    }


def delete_empty_products(
    session: Session, product_ids: list[int], delete_empty_lines: bool = True
) -> dict[str, Any]:
    """Delete products that no entry points at; refuse the whole call otherwise."""
    ids = list(dict.fromkeys(product_ids))
    if not ids:
        raise UsageError("product_ids is empty.")
    products = {
        p.id: p
        for p in session.exec(select(Product).where(col(Product.id).in_(ids))).all()
    }
    problems = [f"product {i}: not found" for i in ids if i not in products]
    used = session.exec(
        select(Entry.product_id, func.count())
        .where(col(Entry.product_id).in_(ids))
        .group_by(col(Entry.product_id))
    ).all()
    problems += [f"product {pid}: still has {n} entries" for pid, n in used]
    if problems:
        raise UsageError("Nothing was deleted. " + "; ".join(problems) + ".")

    deleted: list[str] = []
    line_ids: set[int] = set()
    for pid in ids:
        product = products[pid]
        line, product_type = _coordinates(session, product.product_line_id)
        deleted.append(f"{product_type.name}/{line.name}/{product.name}")
        assert line.id is not None
        line_ids.add(line.id)
        session.delete(product)
    session.flush()
    deleted_lines = []
    if delete_empty_lines:
        for line_id in sorted(line_ids):
            name = _delete_line_if_empty(session, line_id)
            if name:
                deleted_lines.append(name)
    return {"deleted_products": deleted, "deleted_lines": deleted_lines}
