<?php

namespace App\Http\Controllers;

use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

final class InventoryController
{
    public function __invoke(Request $request): Response
    {
        require_once base_path('inventory.php');

        $auth = $request->headers->all('Authorization');
        $key = $request->headers->all('Idempotency-Key');
        [$status, $headers, $body] = nexus_inventory_response(
            base_path(),
            $request->getRealMethod(),
            (string) $request->server->get('REQUEST_URI', ''),
            count($auth) === 1 ? $auth[0] : '',
            count($key) === 1 ? $key[0] : '',
            $request->getContent(),
        );

        return new Response($body, $status, $headers);
    }
}
