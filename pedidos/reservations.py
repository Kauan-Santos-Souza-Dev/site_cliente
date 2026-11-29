"""Reserva de estoque com prazo: expira pedidos não pagos (decisão 88).

Como funciona a reserva?
O checkout já desconta o estoque quando o pedido nasce (decisão 42): as
peças ficam "presas" para aquele pedido. O campo Order.expires_at diz até
quando. Passado o prazo sem pagamento, o pedido vira "expirado" e o
Order.save() devolve as peças ao estoque.

Quem chama a expiração?
1. O comando `python manage.py expirar_pedidos`, para um agendador rodar
   de tempos em tempos (cron, Agendador de Tarefas do Windows, scheduler da
   hospedagem, que ainda não foi escolhida).
2. A expiração "preguiçosa": algumas páginas (produto, adicionar ao
   carrinho, checkout, Meus pedidos) chamam expire_overdue_orders() antes
   de mostrar algo. É uma rede de segurança: mesmo sem agendador, a peça
   volta quando alguém tenta comprá-la.

E se os dois rodarem ao mesmo tempo? Veja expire_order().
"""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from loja.models import StoreSettings

from .models import Order


def overdue_orders(now):
    """Pedidos aguardando pagamento com o prazo vencido.

    Usa o índice (status, expires_at), então é uma consulta rápida mesmo com
    muitos pedidos. Pedido sem prazo (expires_at vazio, os da v1) nunca entra.
    """
    return Order.objects.filter(
        status=Order.Status.AWAITING_PAYMENT, expires_at__lt=now
    )


def expire_order(order_id, now):
    """Expira UM pedido, se ele ainda estiver vencido. Devolve True se expirou.

    Concorrência (duas requisições ao mesmo tempo):
    select_for_update() trava a linha do pedido até o fim da transação. Se o
    comando e uma página tentarem expirar o MESMO pedido juntos, o segundo
    espera o primeiro terminar e, ao reler, o pedido já está "expirado":
    o filtro não o encontra e nada acontece. O mesmo vale se o pagamento
    for confirmado nesse meio-tempo (Etapa 7): o status já não é
    "aguardando". Resultado: o estoque nunca volta em dobro (idempotência).
    """
    with transaction.atomic():
        order = (
            overdue_orders(now)
            .select_for_update()
            .filter(pk=order_id)
            .first()
        )
        if order is None:
            return False  # outro processo já resolveu este pedido
        order.status = Order.Status.EXPIRED
        order.save()  # o save() devolve o estoque (STOCK_RETURNING_TRANSITIONS)
        return True


def cancel_order_by_customer(user, order_id):
    """A cliente cancela o PRÓPRIO pedido aguardando pagamento. Devolve True se cancelou.

    Mesma técnica de expire_order: select_for_update() trava a linha, então
    "cancelar" e "expirar" (ou, na Etapa 7, "pagar") ao mesmo tempo nunca
    devolvem o estoque duas vezes: quem chega depois relê o status novo, não
    encontra um pedido "aguardando" e não faz nada.

    O filtro por `user` é a defesa contra IDOR: pedido de outra conta, sem
    dona ou inexistente dão o mesmo resultado (None -> False).
    """
    with transaction.atomic():
        order = (
            Order.objects
            .select_for_update()
            .filter(pk=order_id, user=user, status=Order.Status.AWAITING_PAYMENT)
            .first()
        )
        if order is None:
            return False
        order.status = Order.Status.CANCELLED
        order.save()  # o save() devolve o estoque (STOCK_RETURNING_TRANSITIONS)
        return True


def extend_reservation_for_whatsapp(user, order_id, now=None):
    """Estende a reserva de um pedido que será finalizado pelo WhatsApp (decisão 110).

    Devolve True se o pedido está apto a seguir para o WhatsApp (aguardando
    pagamento, da conta `user` e dentro do prazo) e False caso contrário.

    Regras:
    - Só estende UMA vez por pedido (reservation_extended_at).
    - NUNCA encurta: se a reserva já termina depois do novo prazo, fica como está.
    - Pedido já vencido não é "ressuscitado": o estoque dele pode já ter voltado.
    - select_for_update() + filtro por `user`: mesma trava e mesma defesa contra
      IDOR das funções acima.
    """
    now = now or timezone.now()
    with transaction.atomic():
        order = (
            Order.objects
            .select_for_update()
            .filter(pk=order_id, user=user, status=Order.Status.AWAITING_PAYMENT)
            .first()
        )
        if order is None:
            return False
        if order.expires_at is not None and order.expires_at <= now:
            return False
        if order.reservation_extended_at is None:
            minutes = StoreSettings.load().whatsapp_reservation_minutes
            new_expiry = now + timedelta(minutes=minutes)
            if order.expires_at is not None and new_expiry > order.expires_at:
                order.expires_at = new_expiry
            order.reservation_extended_at = now
            order.save(update_fields=['expires_at', 'reservation_extended_at', 'updated_at'])
        return True


def expire_overdue_orders(now=None, user=None):
    """Expira todos os pedidos vencidos (ou só os da conta `user`). Devolve quantos.

    Cada pedido é expirado na SUA transação: um problema num pedido não
    desfaz os outros, e as travas duram o mínimo possível.
    """
    now = now or timezone.now()
    orders = overdue_orders(now)
    if user is not None:
        orders = orders.filter(user=user)
    # list(): lê os ids de uma vez, antes de começar a alterar os pedidos.
    order_ids = list(orders.order_by('pk').values_list('pk', flat=True))
    return sum(1 for order_id in order_ids if expire_order(order_id, now))
