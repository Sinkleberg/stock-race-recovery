<?php
declare(strict_types=1);

// Runs only inside the disposable fixture. There is no HTTP entry point.
if (PHP_SAPI !== 'cli' || !is_file('/tmp/b13-owned')) {
    exit(65);
}
$b13_action = $argv[1] ?? '';
$b13_mode = $argv[2] ?? '';
if ($b13_action === 'install') {
    define('WP_INSTALLING', true);
    $_SERVER['HTTP_HOST'] = 'inventory-fixture.invalid';
    $_SERVER['REQUEST_URI'] = '/';
}
ob_start();
require '/var/www/html/wp-load.php';
ob_end_clean();
add_filter('pre_wp_mail', '__return_false', 100);

function check(bool $ok, string $reason): void {
    if (!$ok) {
        throw new RuntimeException($reason);
    }
}

function emit(string $event, array $fields = []): void {
    fwrite(STDOUT, json_encode(['event' => $event] + $fields, JSON_THROW_ON_ERROR) . PHP_EOL);
    fflush(STDOUT);
}

function fixture(string $name): array {
    return json_decode(file_get_contents('/tmp/' . $name . '.json'), true, 512, JSON_THROW_ON_ERROR);
}

function sql(string $statement): int {
    global $wpdb;
    $result = $wpdb->query($statement);
    check($result !== false, 'database_statement_failed');
    return (int) $result;
}

function transaction(callable $operation): array {
    sql('SET SESSION innodb_lock_wait_timeout=40');
    sql('START TRANSACTION');
    try {
        $outcome = $operation();
        sql('COMMIT');
        return $outcome;
    } catch (Throwable $error) {
        sql('ROLLBACK');
        throw $error;
    }
}

function table(string $kind): string {
    global $wpdb;
    return $wpdb->prefix . 'b13_' . $kind;
}

function product(string $sku): WC_Product {
    $row = wc_get_product(wc_get_product_id_by_sku($sku));
    check($row instanceof WC_Product && $row->get_sku() === $sku, 'unknown_sku');
    return $row;
}

function cents($value): int {
    return (int) round((float) $value * 100);
}

function wait_for_gate(string $path): void {
    $deadline = hrtime(true) + 35 * 1000000000;
    do {
        clearstatcache(true, $path);
        if (is_file($path)) {
            return;
        }
        usleep(25000);
    } while (hrtime(true) < $deadline);
    throw new RuntimeException('fixture_gate_timed_out');
}

function init_catalog(): array {
    $data = fixture('catalog');
    update_option('woocommerce_currency', 'USD');
    update_option('woocommerce_calc_taxes', 'no');
    update_option('woocommerce_manage_stock', 'yes');
    update_option('woocommerce_custom_orders_table_enabled', 'yes');

    $parent = new WC_Product_Variable();
    $parent->set_name($data['parent']['name']);
    $parent->set_sku($data['parent']['sku']);
    $parent->set_status('publish');
    $finish = new WC_Product_Attribute();
    $finish->set_name('Finish');
    $finish->set_options(['sand', 'sage']);
    $finish->set_visible(true);
    $finish->set_variation(true);
    $parent->set_attributes([$finish]);
    $parent->save();

    foreach ($data['merchandise'] as $item) {
        if ($item['type'] === 'variation') {
            $product = new WC_Product_Variation();
            $product->set_parent_id($parent->get_id());
            $product->set_attributes(['finish' => $item['finish']]);
        } else {
            $product = new WC_Product_Simple();
            $product->set_name($item['name']);
        }
        $product->set_sku($item['sku']);
        $product->set_status('publish');
        $product->set_regular_price(number_format($item['price_cents'] / 100, 2, '.', ''));
        $product->set_manage_stock(true);
        $product->set_stock_quantity($item['opening_stock']);
        $product->set_stock_status('instock');
        $product->save();
    }
    WC_Product_Variable::sync($parent->get_id());
    sql('CREATE TABLE ' . table('supplier') .
        ' (batch varchar(40) PRIMARY KEY, signature char(64) NOT NULL, sku varchar(60) NOT NULL,' .
        ' delta int NOT NULL, stage varchar(12) NOT NULL) ENGINE=InnoDB');
    sql('CREATE TABLE ' . table('sale') .
        ' (reference varchar(40) PRIMARY KEY, signature char(64) NOT NULL, order_id bigint NULL) ENGINE=InnoDB');
    return ['status' => 'seeded'];
}

function supplier_input(bool $conflicting): array {
    $stream = fopen($conflicting ? '/tmp/supplier-conflict.csv' : '/tmp/supplier.csv', 'rb');
    $header = fgetcsv($stream, 0, ',', '"', '');
    $values = fgetcsv($stream, 0, ',', '"', '');
    $extra = fgetcsv($stream, 0, ',', '"', '');
    fclose($stream);
    check($header === ['batch_id', 'sku', 'warehouse_opening', 'warehouse_count']
        && is_array($values) && count($values) === 4 && $extra === false, 'invalid_supplier_shape');
    [$batch, $sku, $opening, $count] = $values;
    check(preg_match('/^[A-Z0-9-]{1,40}$/D', $batch) === 1
        && preg_match('/^[A-Z0-9-]{1,60}$/D', $sku) === 1
        && ctype_digit($opening) && ctype_digit($count)
        && max((int) $opening, (int) $count) <= 10000, 'invalid_supplier_row');
    $payload = [$batch, $sku, (int) $opening, (int) $count];
    return [
        'batch' => $batch, 'sku' => $sku, 'absolute' => (int) $count,
        'delta' => (int) $count - (int) $opening,
        'signature' => hash('sha256', json_encode($payload, JSON_THROW_ON_ERROR)),
    ];
}

function lock_stock(WC_Product $item): array {
    global $wpdb;
    $ids = $wpdb->get_col($wpdb->prepare(
        "SELECT meta_id FROM {$wpdb->postmeta} WHERE post_id=%d AND meta_key='_stock'",
        $item->get_id()
    ));
    check(count($ids) === 1, 'expected_one_stock_record');
    $metaId = (int) $ids[0];
    $locked = $wpdb->get_row($wpdb->prepare(
        "SELECT meta_value,post_id,meta_key FROM {$wpdb->postmeta} WHERE meta_id=%d FOR UPDATE",
        $metaId
    ));
    check($locked && (int) $locked->post_id === $item->get_id() && $locked->meta_key === '_stock',
        'stock_record_changed_before_lock');
    return ['meta_id' => $metaId, 'stock' => (int) $locked->meta_value];
}

function adjust(WC_Product $item, int $delta, int $before): int {
    check($delta !== 0 && $before + $delta > 0, 'outside_positive_stock_drill');
    $actual = wc_update_product_stock($item, abs($delta), $delta > 0 ? 'increase' : 'decrease');
    check((int) $actual === $before + $delta, 'stock_delta_not_applied');
    return (int) $actual;
}

function apply_supplier(string $mode): array {
    global $wpdb;
    $data = supplier_input($mode === 'conflict');
    $outcome = transaction(function () use ($mode, $data, $wpdb) {
        $ledger = table('supplier');
        sql($wpdb->prepare("INSERT INTO $ledger (batch, signature, sku, delta, stage)
            VALUES (%s,%s,%s,%d,'new') ON DUPLICATE KEY UPDATE batch=batch",
            $data['batch'], $data['signature'], $data['sku'], $data['delta']));
        $entry = $wpdb->get_row($wpdb->prepare("SELECT * FROM $ledger WHERE batch=%s FOR UPDATE", $data['batch']));
        check($entry->signature === $data['signature'], 'conflicting_supplier_batch');
        if ($entry->stage !== 'new') {
            return ['status' => $entry->stage === 'applied' ? 'already_applied' : 'already_reversed'];
        }
        $item = product($data['sku']);
        check($item instanceof WC_Product_Variation && $item->get_manage_stock() === true,
            'expected_managed_variation');
        $locked = lock_stock($item);
        if ($mode === 'overlap') {
            emit('supplier_locked', $locked + [
                'connection' => (int) $wpdb->get_var('SELECT CONNECTION_ID()'),
                'variation' => $item->get_id(), 'pid' => getmypid(),
            ]);
            wait_for_gate('/tmp/b13-release');
        }
        $after = adjust($item, $data['delta'], $locked['stock']);
        check($wpdb->update($ledger, ['stage' => 'applied'], ['batch' => $data['batch']]) === 1,
            'supplier_receipt_not_written');
        return ['status' => 'applied', 'stock_at_commit' => $after];
    });
    if ($mode === 'overlap') {
        emit('supplier_committed', $outcome + ['pid' => getmypid()]);
        // The supervisor interrupts this isolated worker after the committed receipt
        // and before it can send the normal result to its caller.
        wait_for_gate('/tmp/b13-ack');
    }
    return $outcome;
}

function reverse_supplier(): array {
    global $wpdb;
    $data = supplier_input(false);
    return transaction(function () use ($data, $wpdb) {
        $ledger = table('supplier');
        $entry = $wpdb->get_row($wpdb->prepare("SELECT * FROM $ledger WHERE batch=%s FOR UPDATE", $data['batch']));
        check($entry && $entry->signature === $data['signature'], 'supplier_receipt_missing');
        if ($entry->stage === 'reversed') {
            return ['status' => 'already_reversed'];
        }
        check($entry->stage === 'applied', 'supplier_receipt_not_applied');
        $item = product($entry->sku);
        $after = adjust($item, -(int) $entry->delta, lock_stock($item)['stock']);
        check($wpdb->update($ledger, ['stage' => 'reversed'], ['batch' => $data['batch']]) === 1,
            'supplier_reversal_not_written');
        return ['status' => 'reversed', 'stock_at_commit' => $after];
    });
}

function receive_sale(string $mode): array {
    global $wpdb;
    $data = fixture('sale');
    $signature = hash('sha256', json_encode($data, JSON_THROW_ON_ERROR));
    return transaction(function () use ($data, $mode, $signature, $wpdb) {
        $table = table('sale');
        sql($wpdb->prepare("INSERT INTO $table (reference, signature) VALUES (%s,%s)
            ON DUPLICATE KEY UPDATE reference=reference", $data['reference'], $signature));
        $saved = $wpdb->get_row($wpdb->prepare("SELECT * FROM $table WHERE reference=%s FOR UPDATE", $data['reference']));
        check($saved->signature === $signature, 'conflicting_sale');
        if ($saved->order_id) {
            return ['status' => 'already_received', 'id' => (int) $saved->order_id];
        }
        $order = wc_create_order(['status' => 'pending', 'created_via' => 'b13-fixture']);
        check($order instanceof WC_Order, 'native_order_create_failed');
        $order->set_currency($data['currency']);
        $order->update_meta_data('b13_reference', $data['reference']);
        $item = product($data['sku']);
        $line = $order->add_product($item, $data['quantity']);
        check(is_int($line) && $line > 0, 'native_order_line_failed');
        $order->calculate_totals(false);
        if ($mode === 'overlap') {
            emit('sale_entered', [
                'connection' => (int) $wpdb->get_var('SELECT CONNECTION_ID()'),
                'order_id' => $order->get_id(), 'variation' => $item->get_id(),
            ]);
        }
        // Both writers take the exact primary-row lock before Woo can scan or
        // update stock through a secondary index. The order still reduces stock
        // through Woo's native status handler.
        $saleLock = lock_stock($item);
        check($saleLock['stock'] > $data['quantity'], 'outside_positive_stock_drill');
        $order->set_status('processing');
        $order->save();
        wc_maybe_reduce_stock_levels($order->get_id());
        check($wpdb->update($table, ['order_id' => $order->get_id()], ['reference' => $data['reference']]) === 1,
            'sale_receipt_not_written');
        return ['status' => 'received', 'id' => $order->get_id()];
    });
}

function snapshot(): array {
    global $wpdb;
    $catalog = [];
    foreach ($wpdb->get_col("SELECT ID FROM {$wpdb->posts} WHERE post_type IN ('product','product_variation')
        AND post_status NOT IN ('trash','auto-draft') ORDER BY ID") as $id) {
        $item = wc_get_product((int) $id);
        check($item instanceof WC_Product, 'missing_catalog_object');
        $parent = $item->get_parent_id() ? wc_get_product($item->get_parent_id()) : null;
        $lookup = $wpdb->get_row($wpdb->prepare(
            "SELECT sku, stock_quantity, stock_status FROM {$wpdb->prefix}wc_product_meta_lookup WHERE product_id=%d", $id
        ));
        check($lookup !== null, 'missing_catalog_lookup');
        $catalog[] = [
            'id' => (int) $id, 'sku' => $item->get_sku(), 'parent_id' => $parent ? $parent->get_id() : null,
            'parent_sku' => $parent ? $parent->get_sku() : null, 'type' => $item->get_type(),
            'price_cents' => $item->get_price() === '' ? null : cents($item->get_price()),
            'finish' => $item->is_type('variation') ? ($item->get_attributes()['finish'] ?? null) : null,
            'stock' => $item->get_stock_quantity() === null ? null : (int) $item->get_stock_quantity(),
            'stock_status' => $item->get_stock_status(), 'lookup_sku' => $lookup->sku,
            'lookup_stock' => $lookup->stock_quantity === null ? null : (int) $lookup->stock_quantity,
            'lookup_status' => $lookup->stock_status,
        ];
    }
    $orders = [];
    foreach (wc_get_orders(['limit' => -1]) as $order) {
        $lines = [];
        foreach ($order->get_items() as $line) {
            $item = $line->get_product();
            $lines[] = [
                'id' => $line->get_id(), 'parent_id' => $line->get_product_id(),
                'variation_id' => $line->get_variation_id(), 'sku' => $item ? $item->get_sku() : null,
                'quantity' => (int) $line->get_quantity(), 'reduced' => (int) $line->get_meta('_reduced_stock'),
                'subtotal_cents' => cents($line->get_subtotal()), 'total_cents' => cents($line->get_total()),
                'tax_cents' => cents($line->get_total_tax()),
            ];
        }
        $orders[] = [
            'id' => $order->get_id(), 'reference' => $order->get_meta('b13_reference'), 'status' => $order->get_status(),
            'currency' => $order->get_currency(), 'total_cents' => cents($order->get_total()), 'lines' => $lines,
        ];
    }
    $supplier = $wpdb->get_results('SELECT batch, sku, delta, stage FROM ' . table('supplier'), ARRAY_A);
    $sale = $wpdb->get_results('SELECT reference, order_id FROM ' . table('sale'), ARRAY_A);
    $expectedTables = [
        $wpdb->postmeta, $wpdb->prefix . 'wc_product_meta_lookup', $wpdb->prefix . 'wc_orders',
        $wpdb->prefix . 'wc_orders_meta', $wpdb->prefix . 'woocommerce_order_items',
        $wpdb->prefix . 'woocommerce_order_itemmeta', table('supplier'), table('sale'),
    ];
    foreach ($expectedTables as $tableName) {
        $engine = $wpdb->get_var($wpdb->prepare(
            'SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s',
            $tableName
        ));
        check($engine === 'InnoDB', 'non_transactional_fixture_table');
    }
    return ['catalog' => $catalog, 'orders' => $orders, 'supplier' => $supplier, 'sale' => $sale,
        'versions' => ['wordpress' => get_bloginfo('version'), 'woocommerce' => WC_VERSION,
            'mariadb' => $wpdb->get_var('SELECT VERSION()'), 'php' => PHP_VERSION],
        'hpos' => Automattic\WooCommerce\Utilities\OrderUtil::custom_orders_table_usage_is_enabled()];
}

function naive_snapshot(): array {
    $data = supplier_input(false);
    sql('START TRANSACTION');
    try {
        $affected = product($data['sku']);
        $written = wc_update_product_stock($affected, $data['absolute'], 'set');
        check((int) $written === $data['absolute'], 'naive_control_write_failed');
        return snapshot();
    } finally {
        sql('ROLLBACK');
    }
}

ob_start();
try {
    if ($b13_action !== 'install') {
        check(get_option('b13_marker') === 'stock-race-demo' && WP_HTTP_BLOCK_EXTERNAL,
            'wrong_fixture');
    }
    $result = match ($b13_action) {
        'install' => (function () {
            require_once ABSPATH . 'wp-admin/includes/upgrade.php';
            check(!is_blog_installed(), 'fixture_already_installed');
            wp_install('Alder & Finch Fixture', 'fixture_admin', 'fixture@example.test', false, '',
                bin2hex(random_bytes(24)));
            update_option('siteurl', 'http://inventory-fixture.invalid');
            update_option('home', 'http://inventory-fixture.invalid');
            update_option('blog_public', '0');
            update_option('b13_marker', 'stock-race-demo');
            return ['status' => 'installed'];
        })(),
        'activate' => (function () {
            require_once ABSPATH . 'wp-admin/includes/plugin.php';
            check(!is_wp_error(activate_plugin('woocommerce/woocommerce.php')), 'woocommerce_activation_failed');
            return ['status' => 'activated'];
        })(),
        'seed' => init_catalog(),
        'snapshot' => snapshot(),
        'apply' => apply_supplier($b13_mode),
        'reverse' => reverse_supplier(),
        'sale' => receive_sale($b13_mode),
        'naive' => naive_snapshot(),
        default => throw new RuntimeException('unknown_action'),
    };
    ob_end_clean();
    emit('result', ['data' => $result]);
} catch (Throwable $error) {
    ob_end_clean();
    emit('error', ['reason' => $error->getMessage()]);
    exit(2);
}
