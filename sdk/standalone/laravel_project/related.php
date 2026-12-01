<?php

declare(strict_types=1);

function project_query_bad_shape(): never
{
    throw new ProjectRequestError(400, 'invalid_request', 'Check the query body and its parameter types.');
}

function project_query_members(mixed $node, array $allowed): void
{
    if (!$node instanceof stdClass || array_diff(array_keys(get_object_vars($node)), $allowed)) {
        project_query_bad_shape();
    }
}

function project_query_list(mixed $value, int $maximum): array
{
    if ($value === null) {
        return [];
    }
    if (!is_array($value) || !array_is_list($value)) {
        project_query_bad_shape();
    }
    if (count($value) > $maximum) {
        project_invalid('The query exceeds the allowed number of fields, filters or references.');
    }
    return $value;
}

function project_query_visible(array $visible, mixed $name): stdClass
{
    if (!is_string($name)) {
        project_query_bad_shape();
    }
    if (!isset($visible[$name])) {
        project_invalid('This field is unavailable for this operation.');
    }
    return $visible[$name];
}

// The SQL aliases come from the planner. Table/column names are validated
// against the compiled definition. All data (including role predicates) is bound.
function project_query_view(stdClass $profile, string $role, string $resource, stdClass $node, string $alias): array
{
    $definition = $profile->resources->$resource ?? null;
    if ($definition === null) {
        project_missing();
    }
    $grant = $profile->policies->$role->$resource ?? null;
    if ($grant === null || !in_array('GET', $grant->methods, true)) {
        project_denied();
    }
    $visible = ['id' => (object)['type' => 'uuid', 'required' => true]];
    foreach ($definition->fields as $name => $field) {
        if (!$field->private && in_array($name, $grant->fields, true)) {
            $visible[$name] = $field;
        }
    }

    // Every group starts with a presence marker. A matched parent whose
    // requested fields are all NULL still represents an object.
    $select = [$alias . '.id'];
    $projection = [];
    foreach (project_query_list($node->fields ?? null, 32) as $name) {
        $field = project_query_visible($visible, $name);
        if (isset($projection[$name])) {
            project_invalid('Select each readable field only once.');
        }
        $projection[$name] = $field->type;
        $select[] = $alias . '.' . project_quote($name);
    }
    if (!$projection) {
        project_invalid('Select at least one readable field.');
    }

    $conditions = [];
    $values = [];
    foreach ((array)$grant->match as $name => $value) {
        $conditions[] = $alias . '.' . project_quote($name) . ' = ?';
        $values[] = $value;
    }
    $operators = ['eq' => '=', 'ne' => '<>', 'lt' => '<', 'lte' => '<=', 'gt' => '>', 'gte' => '>='];
    foreach (project_query_list($node->where ?? null, 16) as $filter) {
        project_query_members($filter, ['field', 'op', 'value']);
        $name = $filter->field ?? '';
        $field = project_query_visible($visible, $name);
        $op = $filter->op ?? '';
        if (!is_string($op)) {
            project_query_bad_shape();
        }
        if ($op === '') {
            $op = 'eq';
        }
        if (!isset($operators[$op]) || !property_exists($filter, 'value')) {
            project_invalid('Use a supported comparison operator with a typed value.');
        }
        $col = $alias . '.' . project_quote($name);
        $value = $filter->value;
        if ($value === null) {
            if ($op !== 'eq' && $op !== 'ne') {
                project_invalid('Null accepts eq or ne.');
            }
            $conditions[] = $col . ($op === 'eq' ? ' IS NULL' : ' IS NOT NULL');
            continue;
        }
        if ($field->type === 'text' && $op !== 'eq' && $op !== 'ne') {
            project_invalid('This service supports eq and ne on text fields.');
        }
        $value = project_input_value($field, $value);
        $conditions[] = $col . ' ' . $operators[$op] . ' ?';
        $values[] = $value;
    }
    $table = '"r_' . trim(project_quote($resource), '"') . '"';
    return compact('table', 'visible', 'projection', 'select', 'conditions', 'values');
}

function project_query_object(array $row, int &$offset, array $projection): ?array
{
    $present = $row[$offset++] !== null;
    $result = [];
    foreach ($projection as $name => $type) {
        $value = $row[$offset++];
        $result[$name] = $value !== null && $type === 'boolean' ? (bool)$value : $value;
    }
    return $present ? $result : null;
}

// Caller holds a verified database read transaction and authenticates any incoming cursor.
function project_query(PDO $db, stdClass $profile, string $role, string $resource, stdClass $body, string $after): array
{
    project_query_members($body, ['resource', 'fields', 'include', 'where', 'limit']);
    $limit = $body->limit;
    if (!is_int($limit)) {
        project_query_bad_shape();
    }
    if ($limit < 1 || $limit > 100) {
        project_invalid('Use a page limit between 1 and 100.');
    }
    $includes = project_query_list($body->include ?? null, 3);
    $base = project_query_view($profile, $role, $resource, $body, 'base');
    $select = $base['select'];
    $joins = [];
    $values = [];
    $targets = [];
    foreach ($includes as $index => $include) {
        project_query_members($include, ['via', 'fields', 'where']);
        $via = $include->via ?? '';
        if (!is_string($via)) {
            project_query_bad_shape();
        }
        $parent = $base['visible'][$via]->references ?? null;
        if ($parent === null || isset($targets[$via])) {
            project_invalid('Choose distinct readable foreign-key fields.');
        }
        $alias = 'ref' . $index;
        $view = project_query_view($profile, $role, $parent, $include, $alias);
        $targets[$via] = $view['projection'];
        array_push($select, ...$view['select']);
        $on = [$alias . '.id = base.' . project_quote($via), ...$view['conditions']];
        $joins[] = 'LEFT JOIN ' . $view['table'] . ' AS ' . $alias . ' ON ' . implode(' AND ', $on);
        array_push($values, ...$view['values']);
    }
    $sql = 'SELECT ' . implode(',', $select) . ' FROM ' . $base['table'] . ' AS base ' . implode(' ', $joins);
    $where = $base['conditions'];
    array_push($values, ...$base['values']);
    if ($after !== '') {
        $where[] = 'base.id > ?';
        $values[] = $after;
    }
    if ($where) {
        $sql .= ' WHERE ' . implode(' AND ', $where);
    }
    $sql .= ' ORDER BY base.id LIMIT ' . ($limit + 1);
    $rows = project_bound($db, $sql, $values);
    $items = [];
    $last = null;
    $next = null;
    $bytes = 2;
    while (($row = $rows->fetch(PDO::FETCH_NUM)) !== false) {
        if (count($items) === $limit) {
            $next = $last;
            break;
        }
        $last = $row[0];
        $offset = 0;
        $item = ['data' => project_query_object($row, $offset, $base['projection'])];
        foreach ($targets as $via => $projection) {
            $item['related'][$via] = project_query_object($row, $offset, $projection);
        }
        $encoded = json_encode($item, JSON_THROW_ON_ERROR | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $bytes += strlen($encoded) + ($items ? 1 : 0);
        if ($bytes > (8 << 20)) {
            throw new ProjectRequestError(413, 'query_page_too_large', 'Select fewer fields or reduce the page limit.');
        }
        $items[] = $encoded;
    }
    return ['[' . implode(',', $items) . ']', $next];
}
