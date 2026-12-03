<?php

declare(strict_types=1);

$autoload = dirname(__DIR__, 2) . '/vendor/autoload.php';
require is_file($autoload) ? $autoload : '/var/www/html/vendor/autoload.php';

use Carbon\Carbon;
use Illuminate\Filesystem\Filesystem;
use Illuminate\View\Compilers\BladeCompiler;

$checks = 0;
function check(bool $value, string $message): void
{
    global $checks;
    if (!$value) {
        throw new RuntimeException($message);
    }
    ++$checks;
}

function renderCell(string $php, Carbon $date): string
{
    $className         = '';
    $monthAndDayFormat = 'D MMMM YYYY';
    $transaction       = ['date' => $date];
    ob_start();
    eval('?>' . $php);

    return trim((string) preg_replace(['/>\s+/', '/\s+</'], ['>', '<'], (string) ob_get_clean()));
}

$template = (string) file_get_contents(dirname(__DIR__, 2) . '/resources/views/components/lists/groups-large.blade.php');
check(1 === substr_count($template, "format('H:i')"), 'The list must show the time once per row.');
check(
    str_contains($template, "data-date=\"{{ \$transaction['date']->format('Y-m-d') }}\""),
    'Day grouping must keep using the date only.'
);
preg_match('/<td class="\{\{ \$className \}\}">\s*\{\{ \$transaction\[\'date\'\]->isoFormat\(\$monthAndDayFormat\) \}\}.*?<\/td>/s', $template, $match);
check(1 === count($match), 'The date cell must be found.');
$php = (new BladeCompiler(new Filesystem(), sys_get_temp_dir()))->compileString($match[0]);

Carbon::setLocale('uk');
$zone = 'Europe/Kyiv';
check(
    '<td class="">14 березня 2026<span class="text-nowrap">, 09:26</span></td>' === renderCell($php, Carbon::parse('2026-03-14 09:26:53', $zone)),
    'A booked payment must show its local hour and minute.'
);
check(
    str_contains(renderCell($php, Carbon::parse('2026-03-14 23:41:05', $zone)), '14 березня 2026<span class="text-nowrap">, 23:41</span>'),
    'Late evening payments must keep their own day.'
);
check(
    '<td class="">2 квітня 2026</td>' === renderCell($php, Carbon::parse('2026-04-02 00:00:00', $zone)),
    'Entries without a known time must not show a fake midnight.'
);
check(
    str_contains(renderCell($php, Carbon::parse('2026-04-02 00:00:30', $zone)), ', 00:00</span>'),
    'A real payment shortly after midnight must keep its time.'
);
echo 'Passed ' . $checks . " transaction time checks.\n";
