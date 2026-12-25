# Return policy / Politique de retour

Applies to every order. The server enforces each rule below in `create_return_request`.

## Window
- A return can be requested up to **$return_window_days days after delivery**, the delivery
  day being day 0 (so the last day is delivery date + $return_window_days). `get_order` shows it as
  `return_deadline`.
- After that date the request is refused. Do not promise exceptions: a manager handles them
  outside this system.

## Eligible orders and quantities
- Only **delivered** orders (status `delivered`, or `returned` when other lines remain) can be
  returned. Orders that are `pending` or `shipped` cannot: cancel them or wait for delivery.
- The quantity is at most what was bought minus what is already in a non-rejected return
  (`returned_quantity` in `get_order`).

## Reason codes
| code | meaning | allowed for "Beauté & Santé" |
|---|---|---|
| `damaged` | arrived broken or crushed | yes |
| `defective` | does not work | yes |
| `wrong_item` | not the item ordered | yes |
| `not_as_described` | differs from the listing | no |
| `changed_mind` | customer no longer wants it | no |
| `size_issue` | wrong size or fit | no |

Hygiene products (category **Beauté & Santé**) are returnable only when damaged, defective or
the wrong item.

## After the request
1. The return is created with status `requested` and an RMA number (RMA-000123). Give the RMA
   number to the customer.
2. The warehouse receives the parcel (`received`), then the refund is issued (see
   policy://refunds). Return shipping is free for `damaged`, `defective` and `wrong_item`;
   otherwise the customer pays it.

---
FR : le client dispose de $return_window_days jours après la livraison pour demander un retour.
Les produits d'hygiène (Beauté & Santé) ne sont repris que s'ils sont abîmés, défectueux ou non
conformes.
