"""Cobrança Pix de um pedido: cria no Mercado Pago e alinha os prazos (decisão 103).

Quem manda no prazo?
O prazo da cobrança Pix e a reserva do pedido usam o mesmo instante de
expiração. O horário local é contado a partir do início da requisição ao
gateway, para nunca ultrapassar os N minutos de validade do Pix.

Por que a reserva é renovada?
O Pix é gerado DEPOIS do checkout (a cliente pode demorar a clicar em
"Pagar com Pix"). Sem renovar, ela poderia receber um Pix de 30 minutos
para um pedido que expira em 5.

NUNCA encurtar a reserva (decisão 112):
Se a cliente estendeu a reserva pelo "Finalizar pelo WhatsApp" (12 horas) e
depois gera o Pix, a reserva fica com o MAIOR dos dois prazos. O Pix de 30
minutos vence sozinho e o pedido continua valendo; se a cliente voltar e o
Pix já tiver vencido, é gerado um Pix novo (um novo Payment; o antigo fica
no histórico).
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from loja.models import StoreSettings
from pedidos.models import Order

from . import gateway
from .models import Payment

logger = logging.getLogger('pagamentos')

# O Mercado Pago não aceita Pix com prazo menor que 30 minutos.
PIX_MINIMUM_MINUTES = 30


class PixNotAllowed(Exception):
    """O pedido não aguarda mais pagamento (pago, expirado, cancelado...)."""


def pix_minutes():
    """Prazo do Pix, em minutos: o da reserva da loja, nunca menos que 30."""
    return max(StoreSettings.load().reservation_minutes, PIX_MINIMUM_MINUTES)


def _lock_order_awaiting_payment(order_id, now):
    """Trava o pedido e confere que ele ainda aguarda pagamento, dentro do prazo.

    select_for_update(): trava a linha até o fim da transação. Expirar,
    cancelar e gerar o Pix ao mesmo tempo nunca se atropelam: quem chega
    depois espera e relê o status novo. Só funciona dentro de transaction.atomic().
    """
    order = Order.objects.select_for_update().get(pk=order_id)
    if order.status != Order.Status.AWAITING_PAYMENT:
        raise PixNotAllowed
    if order.expires_at is not None and order.expires_at <= now:
        raise PixNotAllowed
    return order


def latest_pix_payment(order):
    """O Pix mais recente do pedido (ou None). Os anteriores ficam só de histórico."""
    return order.payments.filter(method=Payment.Method.PIX).order_by('-created_at', '-pk').first()


def start_pix_payment(order):
    """Gera (ou reaproveita) a cobrança Pix do pedido e devolve o Payment.

    A view já conferiu que o pedido é da conta logada (contra IDOR).

    Três passos, para NÃO segurar a trava do banco durante a chamada de rede:
    1. Com trava: confere o pedido e cria o Payment "criando", com a chave
       de idempotência já gravada. Se o Pix já existe, devolve o mesmo.
    2. Sem trava: chama o Mercado Pago (pode levar alguns segundos).
    3. Com trava: grava IDs, "copia e cola" e prazos.

    Se o passo 2 falhar (GatewayError), o Payment fica "criando" com a MESMA
    chave: a próxima tentativa não cria cobrança duplicada no Mercado Pago.
    Se duas requisições chegarem juntas (clique duplo), as duas mandam a
    mesma chave, o Mercado Pago devolve a mesma cobrança e só a primeira
    grava no passo 3.
    """
    # Passo 1
    with transaction.atomic():
        locked_order = _lock_order_awaiting_payment(order.pk, timezone.now())
        payment = latest_pix_payment(locked_order)
        if payment is None or payment.pix_is_dead(timezone.now()):
            # Primeiro Pix do pedido, ou o anterior venceu (reserva estendida):
            # cria uma cobrança nova, com chave de idempotência nova.
            payment = Payment.objects.create(
                order=locked_order, method=Payment.Method.PIX, amount=locked_order.total,
            )
        elif payment.status != Payment.Status.CREATING:
            return payment  # o Pix ainda vale (ou já foi resolvido): reaproveita

    # Passo 2
    minutes = pix_minutes()
    requested_at = timezone.now()
    charge = gateway.create_pix_order(
        reference=payment.external_reference,
        amount=payment.amount,
        payer_email=order.user.email,
        expiration_minutes=minutes,
        idempotency_key=payment.idempotency_key,
    )

    # Passo 3
    with transaction.atomic():
        locked_order = Order.objects.select_for_update().get(pk=order.pk)
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status != Payment.Status.CREATING:
            return payment  # outra requisição já gravou (clique duplo)
        now = timezone.now()
        payment.status = Payment.Status.PENDING
        payment.gateway_order_id = charge.id
        payment.gateway_payment_id = charge.payment_id
        payment.gateway_status = charge.status
        payment.gateway_status_detail = charge.status_detail
        payment.pix_code = charge.pix_code
        payment.expires_at = requested_at + timedelta(minutes=minutes)
        payment.qr_code_base64 = charge.qr_code_base64
        payment.save()
        # Renova a reserva se o pedido ainda aguarda, mas SÓ PARA MAIS: nunca
        # encurta uma reserva já estendida pelo WhatsApp (decisão 112). Se ele
        # foi cancelado nesse meio-tempo, não mexe: um pagamento que chegue
        # mesmo assim vira "pago após expirar" (v2 Etapa 7b).
        if locked_order.status == Order.Status.AWAITING_PAYMENT and (
            locked_order.expires_at is None or payment.expires_at > locked_order.expires_at
        ):
            locked_order.expires_at = payment.expires_at
            locked_order.save(update_fields=['expires_at', 'updated_at'])

    # Log só com números e status: nada de e-mail, valor ou "copia e cola".
    logger.info(
        'Pix criado: pedido %s, pagamento %s, status no Mercado Pago "%s".',
        order.pk, payment.pk, charge.status,
    )
    return payment


def cancel_pix_charge(order):
    """Cancela no Mercado Pago o Pix de um pedido que a cliente acabou de cancelar.

    Chamado DEPOIS do cancelamento local (que já devolveu o estoque). É
    "melhor esforço": se o Mercado Pago falhar, o pedido continua cancelado
    e só fica um aviso no log. Se a cliente pagar mesmo assim, o webhook
    marca "Pago após expirar" para a dona decidir (decisões 108 e 109).

    Devolve True se cancelou no Mercado Pago.

    A chamada de rede fica FORA da transação (não seguramos trava esperando
    a rede). Depois, com trava, só muda o Payment se ele ainda estiver
    "pendente": se um webhook de pagamento chegou no meio-tempo, ele vence.
    """
    pending = list(
        order.payments
        .filter(method=Payment.Method.PIX, status=Payment.Status.PENDING)
        .exclude(gateway_order_id='')
    )
    if not pending:
        return False  # o Pix nem chegou a ser gerado
    cancelled_any = False
    # Normalmente é um só; pode haver mais de um se um Pix venceu e outro foi gerado.
    for payment in pending:
        try:
            gateway.cancel_order(payment.gateway_order_id)
        except gateway.GatewayError:
            logger.warning('Pix do pedido %s não foi cancelado no Mercado Pago.', order.pk)
            continue
        with transaction.atomic():
            Order.objects.select_for_update().get(pk=order.pk)  # mesma ordem de travas do webhook
            locked = Payment.objects.select_for_update().get(pk=payment.pk)
            if locked.status == Payment.Status.PENDING:
                locked.status = Payment.Status.CANCELLED
                locked.save(update_fields=['status', 'updated_at'])
        cancelled_any = True
        logger.info('Pix do pedido %s cancelado no Mercado Pago.', order.pk)
    return cancelled_any
