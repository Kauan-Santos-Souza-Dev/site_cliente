"""Interação Pix x reserva estendida pelo WhatsApp (decisão 112).

Problema: o Pix da 7a redefinia a reserva do pedido para 30 minutos. Se a cliente
estendesse a reserva (12 h) pelo WhatsApp e depois clicasse em "Pagar com Pix",
a reserva ENCOLHERIA.

Comportamento escolhido: ao gerar o Pix, a reserva nunca diminui (fica com o
MAIOR prazo). O Pix de 30 min vence sozinho e o pedido continua valendo; se a
cliente voltar depois, é gerado um Pix NOVO (novo Payment; o antigo fica no histórico).

O Mercado Pago é simulado (mock): nenhum teste chama a rede.
"""

from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from contas.test_utils import make_customer
from pedidos.models import Order
from pedidos.reservations import expire_overdue_orders

from .models import Payment
from .pix import latest_pix_payment
from .tests import CREATE_PIX, FAKE_TOKEN, fake_charge, make_pending_order

S = Order.Status


@override_settings(MERCADOPAGO_ACCESS_TOKEN=FAKE_TOKEN)
class PixAfterWhatsappExtensionTest(TestCase):
    """Reserva de 12 h (WhatsApp) + Pix de 30 min."""

    def setUp(self):
        self.customer = make_customer()
        self.client.force_login(self.customer)
        self.order = make_pending_order(self.customer)
        # Clica em "Finalizar pelo WhatsApp": reserva de 12 h.
        self.client.post(reverse('finish_by_whatsapp', args=[self.order.pk]))
        self.order.refresh_from_db()
        self.extended_until = self.order.expires_at

    def start_pix(self, **charge):
        with mock.patch(CREATE_PIX, return_value=fake_charge(**charge)):
            return self.client.post(reverse('start_pix', args=[self.order.pk]))

    def test_gerar_pix_nao_encurta_a_reserva_estendida(self):
        self.assertGreater(self.extended_until, timezone.now() + timedelta(hours=11))
        self.start_pix()
        self.order.refresh_from_db()
        self.assertEqual(self.order.expires_at, self.extended_until)  # intacta
        payment = Payment.objects.get()
        # O Pix, esse sim, vale só 30 minutos.
        self.assertAlmostEqual(
            payment.expires_at, timezone.now() + timedelta(minutes=30), delta=timedelta(seconds=30)
        )

    def test_pix_vencido_nao_expira_o_pedido_estendido(self):
        self.start_pix()
        Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        expire_overdue_orders()
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, S.AWAITING_PAYMENT)

    def test_pix_vencido_gera_um_pix_novo_e_guarda_o_antigo(self):
        self.start_pix(id='ORD-VELHA')
        old = Payment.objects.get()
        Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        # A tela do pedido oferece gerar outro Pix.
        response = self.client.get(reverse('order_detail', args=[self.order.pk]))
        self.assertContains(response, 'Gerar um novo Pix')
        self.assertContains(response, 'Finalizar pelo WhatsApp')
        self.start_pix(id='ORD-NOVA')
        self.assertEqual(Payment.objects.filter(order=self.order).count(), 2)
        new = latest_pix_payment(self.order)
        self.assertNotEqual(new.pk, old.pk)
        self.assertNotEqual(new.idempotency_key, old.idempotency_key)
        self.assertEqual(new.gateway_order_id, 'ORD-NOVA')
        old.refresh_from_db()
        self.assertEqual(old.gateway_order_id, 'ORD-VELHA')  # histórico preservado
        self.order.refresh_from_db()
        self.assertEqual(self.order.expires_at, self.extended_until)  # reserva ainda intacta

    def test_pix_ainda_valido_e_reaproveitado(self):
        self.start_pix()
        with mock.patch(CREATE_PIX) as create:
            self.client.post(reverse('start_pix', args=[self.order.pk]))
        create.assert_not_called()
        self.assertEqual(Payment.objects.count(), 1)

    def test_pagina_do_pix_vencido_volta_ao_pedido(self):
        self.start_pix()
        Payment.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        response = self.client.get(reverse('pix_page', args=[self.order.pk]))
        self.assertRedirects(response, reverse('order_detail', args=[self.order.pk]))

    def test_sem_extensao_o_comportamento_da_7a_continua(self):
        """Pedido SEM extensão: o Pix renova a reserva para os 30 min (nunca menos)."""
        order = make_pending_order(self.customer, expires_at=timezone.now() + timedelta(minutes=3))
        with mock.patch(CREATE_PIX, return_value=fake_charge()):
            self.client.post(reverse('start_pix', args=[order.pk]))
        order.refresh_from_db()
        self.assertGreater(order.expires_at, timezone.now() + timedelta(minutes=29))
