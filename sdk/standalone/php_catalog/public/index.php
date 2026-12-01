<?php

declare(strict_types=1);

ini_set('display_errors', '0');
require dirname(__DIR__) . '/catalog.php';

[$status, $headers, $body] = nexus_catalog_response(
    dirname(__DIR__),
    $_SERVER['REQUEST_METHOD'] ?? '',
    $_SERVER['REQUEST_URI'] ?? '',
    $_SERVER['HTTP_AUTHORIZATION'] ?? ''
);
http_response_code($status);
foreach ($headers as $name => $value) {
    header($name . ': ' . $value);
}
echo $body;
