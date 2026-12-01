<?php

namespace App\Http\Controllers;

use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

final class CatalogController
{
    public function __invoke(Request $request): Response
    {
        require_once base_path('catalog.php');

        [$status, $headers, $body] = nexus_catalog_response(
            base_path(),
            $request->getRealMethod(),
            $request->getRequestUri(),
            (string) $request->headers->get('Authorization', ''),
            'nexuscore.laravel-catalog.v1',
        );

        return new Response($body, $status, $headers);
    }
}
