<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\AuditLog;
use Vmbackup\Format;

/**
 * Support bundles (vmbackup.supportbundle, docs/SUPPORT-BUNDLE.md): the state and
 * logs we need to diagnose a problem, prepared as a folder the administrator reads
 * through and deletes from, then packaged and downloaded to send. Nothing is sent
 * by Bootfact itself.
 *
 *   GET  index.php?r=support                       the prepared bundles
 *   GET  index.php?r=support&id=ID                 one bundle's files
 *   GET  index.php?r=support&id=ID&file=PATH       one file, to read
 *   GET  index.php?r=support&id=ID&download=bundle|key
 *   GET  index.php?r=support&case=NUMBER           one support case
 *   POST index.php?r=support  action=prepare|remove|package|delete
 *                             |case_open|case_prepare|case_reply|case_write|case_key|case_close|case_reopen
 *                             |case_delete
 *
 * A support case keeps one names key for all its bundles on the manager, so
 * support's replies are shown in the administrator's own names, and what they
 * write back is turned into the case's placeholders before they copy it out.
 *
 * Administrators only (support.bundle); every step is in the audit log.
 */
final class SupportController extends Controller
{
    private const PREPARE_TIMEOUT = 120;

    public function index(): void
    {
        $this->requireCapability('support.bundle');
        $outgoing = null;
        if ($this->isPost()) {
            $outgoing = $this->change();
            if ($outgoing === null) {
                return;
            }
        }
        $id = $this->queryString('id');
        $download = $this->queryString('download');
        if ($id !== '' && $download !== '') {
            $this->download($id, $download);
            return;
        }

        $error = null;
        $bundles = [];
        $files = [];
        $bundle = null;
        $viewing = null;
        $cases = [];
        $case = null;
        $replies = [];
        $caseNumber = $this->queryString('case');
        try {
            $cases = Format::rows($this->api->get('/support-cases'), 'cases');
            if ($caseNumber !== '') {
                $case = $this->api->get('/support-cases/' . rawurlencode($caseNumber));
                foreach (Format::rows($case, 'replies') as $reply) {
                    $replies[] = $this->api->get('/support-cases/' . rawurlencode($caseNumber) . '/replies/'
                        . rawurlencode(Format::str($reply, 'id', '0')));
                }
            }
            $bundles = Format::rows($this->api->get('/support-bundles'), 'bundles');
            if ($id !== '') {
                $detail = $this->api->get('/support-bundles/' . rawurlencode($id));
                $files = Format::rows($detail, 'files');
                $bundle = is_array($detail['bundle'] ?? null) ? $detail['bundle'] : null;
                $file = $this->queryString('file');
                if ($file !== '') {
                    $viewing = $this->api->get('/support-bundles/' . rawurlencode($id) . '/file', ['path' => $file]);
                }
            }
        } catch (ApiException $apiError) {
            $error = $this->apiMessage($apiError);
        }

        $this->render('support', [
            'title' => 'Support',
            'activeRoute' => 'support',
            'bundles' => $bundles,
            'bundleId' => $id,
            'bundle' => $bundle,
            'files' => $files,
            'viewing' => is_array($viewing) ? $viewing : null,
            'cases' => $cases,
            'case' => is_array($case) ? $case : null,
            'replies' => $replies,
            'outgoing' => $outgoing,
            'error' => $error,
        ]);
    }

    /**
     * One change, then a redirect; except "write", whose answer is shown on the page
     * it was asked from (returned, so nothing of it is kept in a session).
     *
     * @return array<string, mixed>|null
     */
    private function change(): ?array
    {
        $this->requirePost();
        $action = $this->postString('action');
        $id = $this->postString('id');
        $number = $this->postString('case');
        $back = $id !== '' && $action !== 'delete' ? url('support', ['id' => $id]) : url('support');
        if (str_starts_with($action, 'case_')) {
            return $this->changeCase($action, $number);
        }

        try {
            switch ($action) {
                case 'prepare':
                    $days = max(1, min(14, $this->postInt('days', 3)));
                    $keep = $this->postBool('keep_names');
                    $learning = $this->postBool('learning');
                    $made = $this->api->post('/support-bundles', ['days' => $days, 'keep_names' => $keep,
                        'problem' => mb_substr($this->postString('problem'), 0, 2000), 'learning' => $learning],
                        true, self::PREPARE_TIMEOUT);
                    $id = Format::str($made, 'id', '');
                    $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, 'prepare ' . $id,
                        $days . ' day(s) of logs, names ' . ($keep ? 'kept' : 'replaced')
                        . ($learning ? ', may be kept as learning material' : ''));
                    $this->flash('success', 'Prepared. Read through the files below and remove any you would '
                        . 'rather not send, then package it.');
                    $this->redirect(url('support', ['id' => $id]));

                    return null;
                case 'remove':
                    $path = $this->postString('path');
                    $this->api->post('/support-bundles/' . rawurlencode($id) . '/file/delete', ['path' => $path]);
                    $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, 'remove ' . $id,
                        $path);
                    $this->flash('success', $path . ' removed from the bundle.');
                    break;
                case 'package':
                    $packed = $this->api->post('/support-bundles/' . rawurlencode($id) . '/package', []);
                    $changes = is_array($packed['changes'] ?? null) ? $packed['changes'] : [];
                    $removed = is_array($changes['removed'] ?? null) ? count($changes['removed']) : 0;
                    $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, 'package ' . $id,
                        $removed . ' file(s) removed in review');
                    $this->flash('success', 'Packaged and checked again. Download it below and send it.');
                    break;
                case 'delete':
                    $this->api->post('/support-bundles/' . rawurlencode($id) . '/delete', []);
                    $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, 'delete ' . $id,
                        'folder, key and bundle deleted');
                    $this->flash('success', 'Deleted from the manager.');
                    break;
                default:
                    $this->flash('error', 'Unknown action.');
            }
        } catch (ApiException $apiError) {
            $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, $action . ' ' . $id,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', $this->apiMessage($apiError));
        }
        $this->redirect($back);

        return null;
    }

    /**
     * @return array<string, mixed>|null
     */
    private function changeCase(string $action, string $number): ?array
    {
        $path = '/support-cases/' . rawurlencode($number);
        $back = url('support', ['case' => $number]);
        $user = $this->auth->user();
        try {
            switch ($action) {
                case 'case_open':
                    $this->api->post('/support-cases', ['number' => $number, 'title' => $this->postString('title')]);
                    $with = $this->postString('bundle');
                    if ($with !== '') {
                        $this->api->post($path . '/bundles', ['bundle_id' => $with]);
                    }
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'open case ' . $number,
                        $with !== '' ? 'with ' . $with : 'no bundle yet');
                    $this->flash('success', 'Support case ' . $number . ' opened.');
                    break;
                case 'case_prepare':
                    $days = max(1, min(14, $this->postInt('days', 3)));
                    $learning = $this->postBool('learning');
                    $made = $this->api->post($path . '/bundles', ['days' => $days,
                        'problem' => mb_substr($this->postString('problem'), 0, 2000), 'learning' => $learning],
                        true, self::PREPARE_TIMEOUT);
                    $id = Format::str($made, 'id', '');
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'prepare ' . $id,
                        'for case ' . $number . ', ' . $days . ' day(s) of logs, in the case\'s names'
                        . ($learning ? ', may be kept as learning material' : ''));
                    $this->flash('success', 'Prepared in the case\'s names. Read it through, then package it.');
                    $back = url('support', ['id' => $id]);
                    break;
                case 'case_reply':
                    $reply = $this->api->post($path . '/replies', ['text' => $this->postRaw('text'), 'source' => 'pasted']);
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'reply ' . $number,
                        'reply ' . Format::str($reply, 'id', '?') . ' added');
                    $this->flash('success', 'Reply added, shown below in your names.');
                    $back .= '#support-reply-' . Format::str($reply, 'id', '');
                    break;
                case 'case_write':
                    $out = $this->api->post($path . '/outgoing', ['text' => $this->postRaw('text')]);
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'write ' . $number,
                        'an answer put into the case\'s placeholders');

                    return ['text' => Format::str($out, 'text', ''), 'new_names' => (int) ($out['new_names'] ?? 0)];
                case 'case_key':
                    $added = $this->api->post($path . '/keys', ['text' => $this->postRaw('text'),
                        'label' => 'the host bundle']);
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'add key ' . $number,
                        Format::str($added, 'names', '0') . ' name(s) from a host bundle');
                    $this->flash('success', 'The host bundle\'s names are kept with case ' . $number . '.');
                    break;
                case 'case_close':
                case 'case_reopen':
                    $this->api->post($path . '/close', ['reopen' => $action === 'case_reopen']);
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE,
                        ($action === 'case_reopen' ? 'reopen case ' : 'close case ') . $number, '');
                    $this->flash('success', 'Support case ' . $number . ($action === 'case_reopen' ? ' is open again.' : ' closed.'));
                    break;
                case 'case_delete':
                    $gone = $this->api->post($path . '/delete', []);
                    $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, 'delete case ' . $number,
                        'names key, ' . Format::str($gone, 'bundles', '0') . ' bundle(s) and '
                        . Format::str($gone, 'replies', '0') . ' reply(ies) deleted');
                    $this->flash('success', 'Support case ' . $number . ' deleted, with its names key, bundles and replies.');
                    $back = url('support');
                    break;
                default:
                    $this->flash('error', 'Unknown action.');
            }
        } catch (ApiException $apiError) {
            $this->audit->record($user, AuditLog::ACTION_SUPPORT_BUNDLE, $action . ' ' . $number,
                'refused: ' . $this->apiMessage($apiError), 'failure');
            $this->flash('error', $this->apiMessage($apiError));
        }
        $this->redirect($back);

        return null;
    }

    private function download(string $id, string $part): void
    {
        $part = $part === 'key' ? 'key' : 'bundle';
        try {
            $got = $this->api->get('/support-bundles/' . rawurlencode($id) . '/download', ['part' => $part]);
        } catch (ApiException $apiError) {
            $this->flash('error', $this->apiMessage($apiError));
            $this->redirect(url('support', ['id' => $id]));

            return;
        }
        $data = base64_decode(Format::str($got, 'content_b64', ''), true);
        $name = preg_replace('/[^A-Za-z0-9._-]/', '_', Format::str($got, 'filename', 'support-bundle'));
        if (!is_string($data) || !is_string($name)) {
            $this->fail(502, 'Download failed', 'The manager sent something that is not the file.');

            return;
        }
        $this->audit->record($this->auth->user(), AuditLog::ACTION_SUPPORT_BUNDLE, 'download ' . $id,
            $part === 'key' ? 'the names key' : 'the bundle');
        $type = $part === 'key' ? 'text/plain; charset=utf-8'
            : (str_ends_with($name, '.p7m') ? 'application/pkcs7-mime' : 'application/gzip');
        header('Content-Type: ' . $type);
        header('Content-Disposition: attachment; filename="' . $name . '"');
        header('Content-Length: ' . strlen($data));
        header('Cache-Control: no-store');
        echo $data;
    }
}
