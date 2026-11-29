"""Painel de pedidos e de frete para a dona da loja."""

from django import forms
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.db import transaction
from django.template.response import TemplateResponse
from django.utils import timezone

from pagamentos import gateway
from pagamentos.pix import cancel_pix_charge

from .models import Order, OrderItem, ShippingRate
from .whatsapp import format_brl


class ManualPaymentForm(forms.Form):
    """Pede a observação obrigatória de "marcar como pago" (decisão 111)."""

    note = forms.CharField(
        label='Observação (obrigatória)',
        max_length=500,
        widget=forms.Textarea(attrs={'rows': 3}),
        help_text='Como o pagamento foi conferido. Ex.: "Pix recebido no WhatsApp, comprovante conferido".',
    )

    def clean_note(self):
        """Recusa observação só com espaços."""
        note = self.cleaned_data['note'].strip()
        if not note:
            raise forms.ValidationError('Escreva como o pagamento foi conferido.')
        return note


class OrderItemInline(admin.TabularInline):
    """Itens do pedido, só para leitura: o pedido já foi fechado pela cliente."""

    model = OrderItem
    extra = 0
    can_delete = False
    fields = ('product_name', 'size', 'quantity', 'unit_price', 'subtotal_display')
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    @admin.display(description='subtotal')
    def subtotal_display(self, item):
        return format_brl(item.subtotal)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    """Lista de pedidos com busca, filtros e AÇÕES para mudar o status.

    O status é SÓ LEITURA (decisão 87). Ele muda por ações que respeitam a
    tabela de transições do model: "Marcar como enviado", "Marcar como
    entregue" e "Cancelar". A ação "Devolver peças ao estoque" (decisão 97)
    não muda o status: só devolve o estoque de um estorno de peça enviada.
    "Pago" tem DOIS caminhos: o webhook do Mercado Pago (Pix) ou a ação
    "Marcar como pago (acerto pelo WhatsApp)", que exige uma observação e
    fica no histórico do pedido (decisão 111). Não há campo de status para
    editar, então nenhum clique solto vira "pago".
    """

    list_display = ('id', 'customer_name', 'user', 'created_at', 'total_display', 'status', 'expires_at')
    list_display_links = ('id', 'customer_name')
    list_filter = ('status', 'created_at')
    # user__email: busca pelo e-mail da conta (o "__" atravessa a ligação).
    search_fields = ('id', 'customer_name', 'phone', 'user__email')
    # Sem date_hierarchy: ele usa CONVERT_TZ do MySQL, que exige as tabelas de
    # fuso horário instaladas no servidor (no Windows elas não vêm). O filtro
    # lateral por data acima funciona sem isso. Ver DECISIONS.md.
    readonly_fields = (
        'user', 'status', 'shipping_cost', 'total_display',
        'expires_at', 'reservation_extended_at', 'manual_payment_note',
        'shipped_at', 'delivered_at', 'stock_restored_at',
        'created_at', 'updated_at',
    )
    inlines = [OrderItemInline]
    actions = ['mark_paid_manually', 'mark_shipped', 'mark_delivered', 'cancel_orders', 'restore_stock_action']
    fieldsets = (
        ('Pedido', {'fields': (
            'user', 'status', 'shipping_cost', 'total_display',
            'expires_at', 'reservation_extended_at', 'manual_payment_note',
            'shipped_at', 'delivered_at', 'stock_restored_at',
            'created_at', 'updated_at',
        )}),
        ('Entrega', {'fields': (
            'customer_name', 'phone', 'cep', 'street', 'number',
            'complement', 'neighborhood', 'city', 'state',
        )}),
    )

    def get_queryset(self, request):
        """Busca conta e itens de uma vez (evita "N+1": uma consulta por pedido)."""
        return super().get_queryset(request).select_related('user').prefetch_related('items')

    @admin.display(description='total')
    def total_display(self, order):
        return format_brl(order.total)

    # --- Permissões ----------------------------------------------------------

    def has_add_permission(self, request):
        """Pedidos nascem só pelo site: só o checkout reserva o estoque."""
        return False

    def has_delete_permission(self, request, obj=None):
        """Só apaga pedido cancelado ou expirado.

        Esses nunca foram pagos e o estoque já voltou. Pedidos pagos,
        enviados ou estornados são registro de venda e seguem o prazo de
        guarda (decisão 79). Apagar um "aguardando pagamento" sumiria com as
        peças reservadas sem devolvê-las.
        """
        if obj is None:
            return super().has_delete_permission(request)
        return obj.status in (Order.Status.CANCELLED, Order.Status.EXPIRED)

    def get_actions(self, request):
        """Remove a exclusão em massa padrão, que ignoraria a regra acima."""
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions

    # --- Ações em massa ------------------------------------------------------

    def change_status(self, request, queryset, new_status):
        """Muda o status de cada pedido que PODE ir para new_status.

        Um por um, para cada save() aplicar a regra (trava, transição e
        estoque). Os que não podem (ex.: enviar um pedido não pago) são
        pulados e contados na mensagem.
        """
        changed = skipped = 0
        for order in queryset:
            if Order.can_change(order.status, new_status) and order.status != new_status:
                order.status = new_status
                order.save()
                changed += 1
            else:
                skipped += 1
        label = Order.Status(new_status).label.lower()
        self.message_user(request, f'{changed} pedido(s) marcado(s) como "{label}".', messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f'{skipped} pedido(s) pulado(s): o status atual não permite essa mudança.',
                messages.WARNING,
            )

    @admin.action(description='Marcar como pago (acerto pelo WhatsApp)')
    def mark_paid_manually(self, request, queryset):
        """Marca como pago os pedidos aguardando pagamento que a dona já recebeu por fora.

        Fluxo em duas telas (padrão do Django admin): ao escolher a ação, abre uma
        página que pede a observação; ao confirmar (POST com "apply"), aplica.
        A observação é obrigatória e fica no pedido e no histórico do admin.
        """
        form = ManualPaymentForm(request.POST if 'apply' in request.POST else None)
        if 'apply' in request.POST and form.is_valid():
            self.apply_manual_payment(request, queryset, form.cleaned_data['note'])
            return None
        context = {
            **self.admin_site.each_context(request),
            'title': 'Marcar como pago (acerto pelo WhatsApp)',
            'opts': self.model._meta,
            'form': form,
            'orders': queryset,
            'action_name': 'mark_paid_manually',
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(request, 'admin/pedidos/mark_paid_manually.html', context)

    def apply_manual_payment(self, request, queryset, note):
        """Marca cada pedido elegível como pago, com a observação, e cancela o Pix pendente.

        Só vale para pedido AGUARDANDO pagamento e DENTRO do prazo: se já
        expirou, o estoque voltou e a decisão é outra (decisão 108). Cada pedido
        tem a sua transação com trava (select_for_update), como nas outras ações:
        se o webhook confirmar o mesmo pedido ao mesmo tempo, quem chega depois
        relê o status novo e pula.
        """
        paid = skipped = 0
        paid_orders = []
        for pk in list(queryset.values_list('pk', flat=True)):
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=pk)
                if order.status != Order.Status.AWAITING_PAYMENT or (
                    order.expires_at is not None and order.expires_at <= timezone.now()
                ):
                    skipped += 1
                    continue
                order.status = Order.Status.PAID
                order.manual_payment_note = note
                order.save()
                self.log_change(request, order, f'Marcado como pago manualmente (WhatsApp). Observação: {note}')
                paid_orders.append(order)
                paid += 1
        # Fora da transação (chama a rede): se havia um Pix pendente, cancela no
        # Mercado Pago para a cliente não pagar duas vezes. "Melhor esforço".
        if gateway.is_configured():
            for order in paid_orders:
                cancel_pix_charge(order)
        self.message_user(request, f'{paid} pedido(s) marcado(s) como pago.', messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f'{skipped} pedido(s) pulado(s): só vale para pedido aguardando pagamento e ainda dentro do prazo.',
                messages.WARNING,
            )

    @admin.action(description='Marcar como enviado (só pedidos pagos)')
    def mark_shipped(self, request, queryset):
        self.change_status(request, queryset, Order.Status.SHIPPED)

    @admin.action(description='Marcar como entregue (só pedidos enviados)')
    def mark_delivered(self, request, queryset):
        self.change_status(request, queryset, Order.Status.DELIVERED)

    @admin.action(description='Devolver peças ao estoque (só estorno de pedido enviado, com a peça já conferida)')
    def restore_stock_action(self, request, queryset):
        """Devolve o estoque de estornos de peças que já tinham sido enviadas.

        A dona só deve usar depois de RECEBER a peça de volta e conferir que
        está em bom estado. Cada devolução fica no histórico do pedido (quem e
        quando) e em stock_restored_at, e não se repete (decisão 97).
        """
        restored = skipped = 0
        for order in queryset:
            if order.restore_stock_manually():
                self.log_change(request, order, 'Estoque devolvido manualmente após conferir a peça.')
                restored += 1
            else:
                skipped += 1
        self.message_user(request, f'Estoque devolvido em {restored} pedido(s).', messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f'{skipped} pedido(s) pulado(s): só vale para pedido estornado que tinha sido '
                'enviado e ainda não teve o estoque devolvido.',
                messages.WARNING,
            )

    @admin.action(description='Cancelar (só aguardando pagamento; devolve o estoque)')
    def cancel_orders(self, request, queryset):
        self.change_status(request, queryset, Order.Status.CANCELLED)


@admin.register(ShippingRate)
class ShippingRateAdmin(admin.ModelAdmin):
    """Tabela de frete por UF (decisão 90). Preço editável direto na lista."""

    list_display = ('state', 'region', 'price', 'is_provisional')
    list_editable = ('price', 'is_provisional')
    list_filter = ('region', 'is_provisional')

    def changelist_view(self, request, extra_context=None):
        """Mostra um aviso no topo enquanto houver valor PROVISÓRIO."""
        provisional = ShippingRate.objects.filter(is_provisional=True).count()
        if provisional:
            self.message_user(
                request,
                f'{provisional} UF(s) com frete PROVISÓRIO (valor de exemplo). '
                'Confirme os valores reais com a dona e desmarque "PROVISÓRIO".',
                messages.WARNING,
            )
        return super().changelist_view(request, extra_context)
