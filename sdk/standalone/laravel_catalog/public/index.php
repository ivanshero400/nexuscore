<?php

use Illuminate\Http\Request;

ini_set('display_errors', '0');

try {
    require dirname(__DIR__).'/vendor/autoload.php';
    $application = require dirname(__DIR__).'/bootstrap/app.php';
    $application->handleRequest(Request::capture());
} catch (Throwable $exception) {
    http_response_code(503);
    header('Content-Type: application/json');
    header('Cache-Control: no-store');
    echo '{"error":{"code":"catalog_unavailable","message":"The catalog could not start."}}';
}
