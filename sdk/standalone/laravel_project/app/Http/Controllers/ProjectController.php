<?php

namespace App\Http\Controllers;

use Illuminate\Http\Request;
use Symfony\Component\HttpFoundation\Response;

final class ProjectController
{
    public function __invoke(Request $request): Response
    {
        require_once base_path('project.php');
        $auth = $request->headers->all('Authorization');
        $unsupportedHeaders = [
            'idempotency-key', 'if-match', 'if-none-match', 'if-modified-since',
            'if-unmodified-since', 'if-range', 'range', 'x-http-method-override',
        ];
        [$status, $headers, $body] = project_response(
            base_path(),
            $request->getRealMethod(),
            (string) $request->server->get('REQUEST_URI', ''),
            count($auth) === 1 ? $auth[0] : '',
            array_intersect($unsupportedHeaders, $request->headers->keys()) !== [],
            $request->getContent(),
        );
        return new Response($body, $status, $headers);
    }
}
